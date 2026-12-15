"""
Tests: daily pre-generation (04:00) + morning send (07:00).

Covers chunk pagination, idempotent skip/retry, per-user
failure isolation, the concurrency bound, Oracle SQL shape,
send order (word before exercise, Friday context applied at
send time), on-the-fly fallback for missing/failed/unreadable
rows, ancora freshness, scheduler registration, startup
catch-up decisions, config parsing and the Sheets no-op.
"""
import dataclasses
import os
import sys
import threading
import time
from datetime import datetime
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

import config
from config import format_time_of_day, parse_time_of_day, settings
from prompts import Prompts
from services.daily_pregen import iter_user_chunks, pregenerate_all
from services.oracle_storage import OracleStorage
from services.sheets import SheetsService

TODAY = "2026-12-15"  # a Tuesday
FRIDAY = datetime(2026, 12, 18, 4, 0)
assert FRIDAY.weekday() == 4


class FakePregenStorage:
    """In-memory storage with pre-generation support."""

    supports_pregeneration = True

    def __init__(self, chat_ids=(), blocked=()):
        self.chat_ids = sorted(chat_ids)
        self.blocked = set(blocked)
        self.rows = {}  # (chat_id, date) -> dict
        self.list_calls = []

    def list_eligible_chat_ids(self, after_chat_id=None, limit=50):
        self.list_calls.append((after_chat_id, limit))
        return [
            cid for cid in self.chat_ids
            if cid not in self.blocked
            and (after_chat_id is None or cid > after_chat_id)
        ][:limit]

    def get_pregenerated(self, chat_id, date_str):
        row = self.rows.get((chat_id, date_str))
        return dict(row) if row else None

    def save_pregenerated(self, chat_id, date_str, exercise_text,
                          pending_context=None, word=None,
                          word_message=None):
        existing = self.rows.get((chat_id, date_str))
        if existing and existing["status"] == "sent":
            return
        self.rows[(chat_id, date_str)] = {
            "chat_id": chat_id, "date": date_str,
            "exercise_text": exercise_text,
            "pending_context": pending_context,
            "word": word, "word_message": word_message,
            "status": "ready", "error_message": None,
        }

    def mark_pregenerated_sent(self, chat_id, date_str):
        row = self.rows.get((chat_id, date_str))
        if row and row["status"] != "sent":
            row["status"] = "sent"

    def mark_pregenerated_failed(self, chat_id, date_str, error=None):
        row = self.rows.setdefault((chat_id, date_str), {
            "chat_id": chat_id, "date": date_str,
            "exercise_text": None, "pending_context": None,
            "word": None, "word_message": None,
            "status": "failed", "error_message": None,
        })
        if row["status"] != "sent":
            row["status"] = "failed"
            row["error_message"] = error


def content_for(chat_id):
    return {
        "exercise_text": f"ESERCIZIO {chat_id}",
        "pending_context": None,
        "word": "die Wolke",
        "word_message": f"PAROLA {chat_id}",
    }


class TestIterUserChunks(unittest.TestCase):
    def test_keyset_pagination(self):
        storage = FakePregenStorage([5, 1, 3, 2, 4], blocked={3})
        chunks = list(iter_user_chunks(storage, 2))
        self.assertEqual(chunks, [[1, 2], [4, 5]])
        self.assertEqual(
            storage.list_calls, [(None, 2), (2, 2), (5, 2)],
        )

    def test_empty(self):
        self.assertEqual(
            list(iter_user_chunks(FakePregenStorage([]), 50)), [],
        )

    def test_non_ascending_raises_instead_of_looping(self):
        storage = MagicMock()
        storage.list_eligible_chat_ids.side_effect = [[1, 2], [1, 2]]
        with self.assertRaises(RuntimeError):
            list(iter_user_chunks(storage, 2))


class TestPregenerateAll(unittest.TestCase):
    def test_skip_ready_and_sent_retry_failed_generate_missing(self):
        storage = FakePregenStorage([1, 2, 3, 4])
        storage.save_pregenerated(1, TODAY, "READY")
        storage.save_pregenerated(2, TODAY, "SENT")
        storage.mark_pregenerated_sent(2, TODAY)
        storage.mark_pregenerated_failed(3, TODAY, error="quota")
        generated = []

        def generate(chat_id):
            generated.append(chat_id)
            return content_for(chat_id)

        stats = pregenerate_all(
            storage, generate, TODAY, chunk_size=2, concurrency=1,
        )
        self.assertEqual(sorted(generated), [3, 4])
        self.assertEqual(stats.total, 4)
        self.assertEqual(stats.generated, 2)
        self.assertEqual(stats.skipped_ready, 1)
        self.assertEqual(stats.skipped_sent, 1)
        self.assertEqual(stats.failed, 0)
        self.assertEqual(stats.chunks, 2)
        # Ready/sent rows untouched; failed row now ready.
        self.assertEqual(
            storage.rows[(1, TODAY)]["exercise_text"], "READY")
        self.assertEqual(storage.rows[(2, TODAY)]["status"], "sent")
        self.assertEqual(storage.rows[(3, TODAY)]["status"], "ready")

    def test_per_user_failure_isolation(self):
        storage = FakePregenStorage([1, 2, 3])

        def generate(chat_id):
            if chat_id == 2:
                raise RuntimeError("gemini down")
            return content_for(chat_id)

        stats = pregenerate_all(
            storage, generate, TODAY, chunk_size=50, concurrency=2,
        )
        self.assertEqual(stats.generated, 2)
        self.assertEqual(stats.failed, 1)
        self.assertEqual(storage.rows[(2, TODAY)]["status"], "failed")
        self.assertIn(
            "gemini down", storage.rows[(2, TODAY)]["error_message"])
        self.assertEqual(storage.rows[(1, TODAY)]["status"], "ready")
        self.assertEqual(storage.rows[(3, TODAY)]["status"], "ready")

    def test_empty_exercise_counts_as_failure(self):
        storage = FakePregenStorage([1])
        stats = pregenerate_all(
            storage, lambda cid: {"exercise_text": "  "}, TODAY,
        )
        self.assertEqual(stats.failed, 1)
        self.assertEqual(storage.rows[(1, TODAY)]["status"], "failed")

    def test_concurrency_bound(self):
        storage = FakePregenStorage(range(1, 7))
        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def generate(chat_id):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return content_for(chat_id)

        stats = pregenerate_all(
            storage, generate, TODAY, chunk_size=6, concurrency=2,
        )
        self.assertEqual(stats.generated, 6)
        self.assertEqual(active["max"], 2)

    def test_concurrency_hard_capped_at_3(self):
        storage = FakePregenStorage(range(1, 9))
        lock = threading.Lock()
        active = {"now": 0, "max": 0}

        def generate(chat_id):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.03)
            with lock:
                active["now"] -= 1
            return content_for(chat_id)

        pregenerate_all(
            storage, generate, TODAY, chunk_size=8, concurrency=99,
        )
        self.assertLessEqual(active["max"], 3)

    def test_unsupported_backend_is_noop(self):
        storage = SheetsService()
        called = []
        stats = pregenerate_all(
            storage, lambda cid: called.append(cid), TODAY,
        )
        self.assertEqual(called, [])
        self.assertEqual(stats.total, 0)

    def test_list_failure_recorded_not_raised(self):
        storage = FakePregenStorage([1])
        storage.list_eligible_chat_ids = MagicMock(
            side_effect=RuntimeError("db down"))
        stats = pregenerate_all(storage, content_for, TODAY)
        self.assertEqual(stats.list_error, "db down")
        self.assertEqual(stats.generated, 0)


class TestSheetsNoop(unittest.TestCase):
    def test_sheets_defaults(self):
        storage = SheetsService()
        self.assertFalse(storage.supports_pregeneration)
        self.assertEqual(storage.list_eligible_chat_ids(), [])
        self.assertIsNone(storage.get_pregenerated(1, TODAY))
        self.assertIsNone(storage.save_pregenerated(1, TODAY, "x"))
        self.assertIsNone(storage.mark_pregenerated_sent(1, TODAY))
        self.assertIsNone(storage.mark_pregenerated_failed(1, TODAY))


class RecordingCursor:
    def __init__(self, pool):
        self.pool = pool
        self.rows = []

    def execute(self, sql, params=None):
        self.pool.calls.append((sql, params or {}))
        self.rows = self.pool.results.pop(0) if self.pool.results else []

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def close(self):
        pass


class RecordingPool:
    def __init__(self, results=()):
        self.calls = []
        self.results = list(results)

    def acquire(self):
        pool = self

        class Conn:
            def cursor(self):
                return RecordingCursor(pool)

            def commit(self):
                pass

            def rollback(self):
                pass

        return Conn()

    def release(self, conn):
        pass

    def close(self):
        pass


class TestOraclePregenSql(unittest.TestCase):
    def _storage(self, results=()):
        pool = RecordingPool(results)
        return OracleStorage(pool_factory=lambda: pool), pool

    def test_supports_and_list_eligible_keyset(self):
        storage, pool = self._storage(results=[[(10,), (20,)]])
        self.assertTrue(storage.supports_pregeneration)
        self.assertEqual(
            storage.list_eligible_chat_ids(after_chat_id=5, limit=2),
            [10, 20],
        )
        sql, params = pool.calls[0]
        self.assertIn("COALESCE(tier, 'free') <> 'blocked'", sql)
        self.assertIn("chat_id > :after_chat_id", sql)
        self.assertIn("ORDER BY chat_id", sql)
        self.assertIn("FETCH FIRST :limit ROWS ONLY", sql)
        self.assertEqual(params, {"after_chat_id": 5, "limit": 2})

    def test_get_pregenerated_mapping(self):
        storage, pool = self._storage(results=[[
            ("ESERCIZIO", "PENDING", "die Wolke", "PAROLA",
             "ready", None),
        ]])
        row = storage.get_pregenerated(7, TODAY)
        self.assertEqual(row["exercise_text"], "ESERCIZIO")
        self.assertEqual(row["pending_context"], "PENDING")
        self.assertEqual(row["word"], "die Wolke")
        self.assertEqual(row["status"], "ready")
        self.assertIn("daily_pregenerated", pool.calls[0][0])

    def test_get_pregenerated_missing(self):
        storage, _pool = self._storage(results=[[]])
        self.assertIsNone(storage.get_pregenerated(7, TODAY))

    def test_save_merge_never_overwrites_sent(self):
        storage, pool = self._storage()
        storage.save_pregenerated(
            7, TODAY, "ESERCIZIO", pending_context="PENDING",
            word="die Wolke", word_message="PAROLA",
        )
        sql, params = pool.calls[0]
        self.assertIn("MERGE INTO daily_pregenerated", sql)
        self.assertIn("WHERE d.status <> 'sent'", sql)
        self.assertIn("'ready'", sql)
        self.assertEqual(params["exercise_text"], "ESERCIZIO")
        self.assertEqual(params["pending_context"], "PENDING")

    def test_mark_sent_and_failed(self):
        storage, pool = self._storage()
        storage.mark_pregenerated_sent(7, TODAY)
        sql, _ = pool.calls[0]
        self.assertIn("status = 'sent'", sql)
        self.assertIn("status <> 'sent'", sql)

        storage.mark_pregenerated_failed(7, TODAY, error="x" * 3000)
        sql, params = pool.calls[1]
        self.assertIn("MERGE INTO daily_pregenerated", sql)
        self.assertIn("'failed'", sql)
        self.assertIn("WHERE d.status <> 'sent'", sql)
        self.assertEqual(len(params["error_message"]), 2000)


class TestConfigParsing(unittest.TestCase):
    def test_parse_time_of_day(self):
        self.assertEqual(parse_time_of_day("04:00", (7, 0)), (4, 0))
        self.assertEqual(parse_time_of_day("7:30", (4, 0)), (7, 30))
        self.assertEqual(parse_time_of_day(" 23:59 ", (4, 0)), (23, 59))
        for bad in ("", "24:00", "07:60", "7", "07:00:00", "abc", None):
            self.assertEqual(parse_time_of_day(bad, (7, 0)), (7, 0))

    def test_format_time_of_day(self):
        self.assertEqual(format_time_of_day((4, 0)), "04:00")
        self.assertEqual(format_time_of_day((7, 30)), "07:30")

    def test_env_bool_and_bounded_int(self):
        with patch.dict(os.environ, {"PREGEN_ENABLED": "false"}):
            self.assertFalse(config._env_bool("PREGEN_ENABLED", True))
        with patch.dict(os.environ, {"PREGEN_ENABLED": "banana"}):
            self.assertTrue(config._env_bool("PREGEN_ENABLED", True))
        with patch.dict(os.environ, {"PREGEN_CONCURRENCY": "99"}):
            self.assertEqual(
                config._env_bounded_int("PREGEN_CONCURRENCY", 2, 1, 3), 3)
        with patch.dict(os.environ, {"PREGEN_CONCURRENCY": "0"}):
            self.assertEqual(
                config._env_bounded_int("PREGEN_CONCURRENCY", 2, 1, 3), 1)

    def test_env_timezone_default_and_invalid(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TIMEZONE", None)
            self.assertEqual(config._env_timezone().key, "Europe/Zurich")
        with patch.dict(os.environ, {"TIMEZONE": "Not/AZone"}):
            self.assertEqual(config._env_timezone().key, "Europe/Zurich")
        with patch.dict(os.environ, {"TIMEZONE": "Europe/Rome"}):
            self.assertEqual(config._env_timezone().key, "Europe/Rome")

    def test_settings_defaults(self):
        if any(k in os.environ for k in (
            "PREGENERATE_TIME", "MORNING_TIME", "PREGEN_ENABLED",
            "PREGEN_CHUNK_SIZE", "PREGEN_CONCURRENCY", "TIMEZONE",
        )):
            self.skipTest("pregen env overrides present")
        self.assertEqual(settings.pregenerate_time, (4, 0))
        self.assertEqual(settings.morning_time, (7, 0))
        self.assertTrue(settings.pregen_enabled)
        self.assertEqual(settings.pregen_chunk_size, 50)
        self.assertEqual(settings.pregen_concurrency, 2)
        self.assertEqual(settings.timezone.key, "Europe/Zurich")


class BotFakeStorage(FakePregenStorage):
    """FakePregenStorage + the rest of the bot-facing surface."""

    def __init__(self, chat_ids=(), events=None):
        super().__init__(chat_ids)
        self.events = events if events is not None else []
        self.contexts = {}
        self.last_word = {}
        self.last_run = {}
        self.get_pregenerated_error = None
        self.save_pregenerated_error = None
        self.get_pregenerated_calls = 0

    def get_context(self, chat_id=None):
        return self.contexts.get(
            chat_id, f"Parole A1:\n- der Hund — il cane (user {chat_id})")

    def get_user_level(self, chat_id=None):
        return "A1"

    def get_last_word_of_day(self, chat_id=None):
        return self.last_word.get(chat_id)

    def set_last_word_of_day(self, word, date_str, chat_id=None):
        self.events.append(("set_last_word", chat_id, word))
        self.last_word[chat_id] = (word, date_str)

    def update_exercise(self, text, chat_id=None):
        self.events.append(("update_exercise", chat_id, text))

    def update_context(self, text, chat_id=None):
        self.events.append(("update_context", chat_id, text))

    def get_last_run_date(self, chat_id=None):
        return self.last_run.get(chat_id)

    def get_pregenerated(self, chat_id, date_str):
        self.get_pregenerated_calls += 1
        if self.get_pregenerated_error:
            raise self.get_pregenerated_error
        return super().get_pregenerated(chat_id, date_str)

    def save_pregenerated(self, *args, **kwargs):
        self.events.append(("save_pregenerated", args[0]))
        if self.save_pregenerated_error:
            raise self.save_pregenerated_error
        return super().save_pregenerated(*args, **kwargs)


def gemini_fake(exercise="ESERCIZIO FRESCO"):
    gemini = MagicMock()

    def generate(prompt):
        if "FAILME" in prompt:
            raise RuntimeError("gemini down")
        if "Scelta di una parola" in prompt:
            return '{"german": "die Wolke", "italian": "la nuvola"}'
        if "Parola del giorno" in prompt:
            return "PAROLA DEL GIORNO TESTO"
        return exercise

    gemini.generate_content.side_effect = generate
    return gemini


class BotTestCase(unittest.TestCase):
    def setUp(self):
        import bot as bot_module
        self.bot_module = bot_module
        self.events = []
        self.fake_bot = MagicMock()
        self.fake_bot.send_message.side_effect = (
            lambda chat_id, text, **kw: self.events.append(
                ("send", chat_id, text)))
        self.storage = BotFakeStorage(events=self.events)
        self.gemini = gemini_fake()
        self._patches = [
            patch.object(bot_module, "bot", self.fake_bot),
            patch.object(bot_module, "storage_service", self.storage),
            patch.object(bot_module, "gemini_service", self.gemini),
            patch.object(bot_module, "access_service", MagicMock()),
            patch.object(bot_module, "payment_service", MagicMock()),
            patch.object(
                bot_module, "send_payment_request",
                side_effect=lambda **kw: self.events.append(
                    ("payment", kw["chat_id"]))),
            patch.object(
                bot_module, "exit_conversation_for_daily_exercise",
                side_effect=lambda storage, chat_id: self.events.append(
                    ("exit_conversation", chat_id))),
            patch.object(
                bot_module, "save_last_run_date",
                side_effect=lambda storage, date, chat_id=None:
                self.events.append(("save_last_run", chat_id, date))),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])

    def sent_texts(self, chat_id=None):
        return [
            text for kind, cid, text in
            (e for e in self.events if e[0] == "send")
            if chat_id is None or cid == chat_id
        ]


class TestMorningSendAll(BotTestCase):
    def test_ready_row_word_before_exercise_friday_context_at_send(self):
        self.storage.chat_ids = [1]
        self.storage.save_pregenerated(
            1, TODAY, "ESERCIZIO PRONTO",
            pending_context="NUOVE PAROLE",
            word="die Wolke", word_message="PAROLA PRONTA",
        )
        self.events.clear()
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_pregenerated"], 1)
        self.gemini.generate_content.assert_not_called()
        texts = self.sent_texts(1)
        # word + exercise + home-keyboard prompt + progress card
        self.assertEqual(len(texts), 4)
        self.assertIn("PAROLA PRONTA", texts[0])
        self.assertIn("ESERCIZIO PRONTO", texts[1])
        kinds = [e[0] for e in self.events]
        # Friday pending context applied at send time, after
        # the exercise went out; word recorded; row marked
        # sent; conversation exit + payment + streak preserved.
        self.assertLess(
            kinds.index("update_exercise"),
            kinds.index("update_context"),
        )
        self.assertIn(("set_last_word", 1, "die Wolke"), self.events)
        self.assertIn(("exit_conversation", 1), self.events)
        self.assertIn(("payment", 1), self.events)
        self.assertIn(("save_last_run", 1, TODAY), self.events)
        self.assertEqual(self.storage.rows[(1, TODAY)]["status"], "sent")

    def test_missing_row_fallback_generates_stores_then_sends(self):
        self.storage.chat_ids = [1]
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_fallback"], 1)
        texts = self.sent_texts(1)
        self.assertIn("PAROLA DEL GIORNO TESTO", texts[0])
        self.assertIn("ESERCIZIO FRESCO", texts[1])
        kinds = [e[0] for e in self.events]
        self.assertLess(
            kinds.index("save_pregenerated"), kinds.index("send"))
        self.assertEqual(self.storage.rows[(1, TODAY)]["status"], "sent")

    def test_failed_row_retried_and_failure_isolation(self):
        self.storage.chat_ids = [1, 2]
        self.storage.contexts[1] = "FAILME context"
        self.storage.mark_pregenerated_failed(1, TODAY, error="quota")
        self.storage.save_pregenerated(
            2, TODAY, "ESERCIZIO DUE", word_message="PAROLA DUE")
        self.events.clear()
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["sent_pregenerated"], 1)
        # User 1 got a visible error, user 2 got word+exercise.
        self.assertTrue(any(
            "ancora" in t for t in self.sent_texts(1)))
        # word + exercise + home-keyboard prompt + progress card
        self.assertEqual(len(self.sent_texts(2)), 4)
        self.assertEqual(self.storage.rows[(1, TODAY)]["status"], "failed")
        self.assertEqual(self.storage.rows[(2, TODAY)]["status"], "sent")

    def test_sent_row_skipped_and_catch_up_skips_already_run(self):
        self.storage.chat_ids = [1, 2]
        self.storage.save_pregenerated(1, TODAY, "GIA INVIATO")
        self.storage.mark_pregenerated_sent(1, TODAY)
        self.storage.last_run[2] = TODAY
        stats = self.bot_module.run_morning_send_all(
            catch_up=True, now=datetime(2026, 12, 15, 8, 0))
        self.assertEqual(stats["skipped_sent"], 1)
        self.assertEqual(stats["skipped_already_run"], 1)
        self.assertEqual(self.sent_texts(), [])
        self.gemini.generate_content.assert_not_called()

    def test_unreadable_table_falls_back_and_still_sends(self):
        # Deploy ahead of migration 0007: get/save raise, the
        # send must degrade to on-the-fly generation.
        self.storage.chat_ids = [1]
        self.storage.get_pregenerated_error = RuntimeError(
            "ORA-00942: table or view does not exist")
        self.storage.save_pregenerated_error = RuntimeError(
            "ORA-00942: table or view does not exist")
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_fallback"], 1)
        # word + exercise + home-keyboard prompt + progress card
        self.assertEqual(len(self.sent_texts(1)), 4)

    def test_chunks_walked_in_order(self):
        self.storage.chat_ids = [1, 2, 3]
        for cid in (1, 2, 3):
            self.storage.save_pregenerated(cid, TODAY, f"ES {cid}")
        with patch.object(
            self.bot_module, "settings",
            dataclasses.replace(settings, pregen_chunk_size=2),
        ):
            stats = self.bot_module.run_morning_send_all(
                now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["chunks"], 2)
        self.assertEqual(stats["sent_pregenerated"], 3)


class TestPregenerationTask(BotTestCase):
    def test_friday_pending_context_stored_not_applied(self):
        self.storage.chat_ids = [1]
        self.gemini = gemini_fake(
            exercise=(
                "ESERCIZIO VENERDI\n"
                f"{Prompts.MARKER_SUMMARY}\n"
                "CONTESTO AGGIORNATO"
            ))
        with patch.object(self.bot_module, "gemini_service", self.gemini):
            stats = self.bot_module.run_pregeneration_task(now=FRIDAY)
        self.assertEqual(stats.generated, 1)
        row = self.storage.rows[(1, "2026-12-18")]
        self.assertEqual(row["exercise_text"], "ESERCIZIO VENERDI")
        self.assertEqual(row["pending_context"], "CONTESTO AGGIORNATO")
        self.assertEqual(row["word"], "die Wolke")
        self.assertIn("PAROLA DEL GIORNO", row["word_message"])
        # Nothing sent, context not yet updated at 04:00.
        self.assertEqual(self.sent_texts(), [])
        self.assertNotIn(
            "update_context", [e[0] for e in self.events])

    def test_word_failure_still_stores_exercise(self):
        self.storage.chat_ids = [1]
        gemini = MagicMock()
        gemini.generate_content.side_effect = [
            "ESERCIZIO OK", RuntimeError("word quota"),
        ]
        with patch.object(self.bot_module, "gemini_service", gemini):
            stats = self.bot_module.run_pregeneration_task(
                now=datetime(2026, 12, 15, 4, 0))
        self.assertEqual(stats.generated, 1)
        row = self.storage.rows[(1, TODAY)]
        self.assertEqual(row["exercise_text"], "ESERCIZIO OK")
        self.assertIsNone(row["word"])
        self.assertIsNone(row["word_message"])

    def test_disabled_and_sheets_skip(self):
        self.storage.chat_ids = [1]
        with patch.object(
            self.bot_module, "settings",
            dataclasses.replace(settings, pregen_enabled=False),
        ):
            self.assertIsNone(self.bot_module.run_pregeneration_task())
        with patch.object(
            self.bot_module, "storage_service", SheetsService(),
        ):
            self.assertIsNone(self.bot_module.run_pregeneration_task())
        self.gemini.generate_content.assert_not_called()


class TestAncoraFresh(BotTestCase):
    def test_ancora_generates_fresh_and_ignores_pregenerated(self):
        self.storage.chat_ids = [1]
        self.storage.save_pregenerated(
            1, TODAY, "ESERCIZIO PRONTO", word_message="PAROLA PRONTA")
        self.events.clear()
        self.bot_module.run_morning_task(chat_id=1, is_auto=False)
        texts = self.sent_texts(1)
        # exercise + home-keyboard prompt + progress card
        self.assertEqual(len(texts), 3)
        self.assertIn("ESERCIZIO FRESCO", texts[0])
        self.assertEqual(self.storage.get_pregenerated_calls, 0)
        self.assertEqual(self.storage.rows[(1, TODAY)]["status"], "ready")


class TestSchedulerAndCatchUp(BotTestCase):
    def test_schedule_oracle_two_jobs(self):
        scheduler = MagicMock()
        self.bot_module.schedule_daily_jobs(scheduler)
        calls = scheduler.add_job.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["id"], "daily_pregenerate")
        self.assertEqual(
            (calls[0].kwargs["hour"], calls[0].kwargs["minute"]),
            settings.pregenerate_time,
        )
        self.assertEqual(calls[1].kwargs["id"], "daily_morning_send")
        self.assertEqual(
            (calls[1].kwargs["hour"], calls[1].kwargs["minute"]),
            settings.morning_time,
        )

    def test_schedule_sheets_only_morning_job(self):
        scheduler = MagicMock()
        with patch.object(
            self.bot_module, "storage_service", SheetsService(),
        ):
            self.bot_module.schedule_daily_jobs(scheduler)
        calls = scheduler.add_job.call_args_list
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs["id"], "daily_morning_send")

    def test_schedule_pregen_disabled_only_morning_job(self):
        scheduler = MagicMock()
        with patch.object(
            self.bot_module, "settings",
            dataclasses.replace(settings, pregen_enabled=False),
        ):
            self.bot_module.schedule_daily_jobs(scheduler)
        self.assertEqual(len(scheduler.add_job.call_args_list), 1)

    def test_decide_startup_catch_up(self):
        decide = self.bot_module.decide_startup_catch_up
        day = datetime(2026, 12, 15)
        # Before 04:00: scheduler will fire.
        self.assertIsNone(decide(
            day.replace(hour=3), "2026-12-14",
            supports_pregeneration=True, pregen_enabled=True))
        # 04:00-07:00: catch up pre-generation (even if a
        # manual ancora already marked today).
        self.assertEqual(decide(
            day.replace(hour=5), TODAY,
            supports_pregeneration=True, pregen_enabled=True),
            "pregenerate")
        # Sheets / disabled: nothing to catch up before 07:00.
        self.assertIsNone(decide(
            day.replace(hour=5), "2026-12-14",
            supports_pregeneration=False, pregen_enabled=True))
        self.assertIsNone(decide(
            day.replace(hour=5), "2026-12-14",
            supports_pregeneration=True, pregen_enabled=False))
        # After 07:00: catch up the send only if not run today.
        self.assertEqual(decide(
            day.replace(hour=8), "2026-12-14",
            supports_pregeneration=True, pregen_enabled=True), "send")
        self.assertIsNone(decide(
            day.replace(hour=8), TODAY,
            supports_pregeneration=True, pregen_enabled=True))


if __name__ == "__main__":
    unittest.main()
