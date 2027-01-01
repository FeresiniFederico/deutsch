"""
Tests: always-ready next exercise + morning send (07:00).

Covers chunk pagination, Oracle SQL shape (legacy
daily_pregenerated + next_exercise), consuming the stored
next exercise instantly (word generated separately), async
replenishment after consumption/correction with duplicate
guard, synchronous fallback for missing/failed slots (never
empty/silent), no 04:00 job, scheduler/catch-up, config
parsing.
"""
import dataclasses
import os
import sys
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

import config
from config import format_time_of_day, parse_time_of_day, settings
from prompts import Prompts
from services.daily_pregen import iter_user_chunks
from services.oracle_storage import OracleStorage

TODAY = "2026-12-15"  # a Tuesday


class FakePregenStorage:
    """In-memory storage with pre-generation support."""

    supports_pregeneration = True
    supports_sent_daily = True

    def __init__(self, chat_ids=(), blocked=()):
        self.chat_ids = sorted(chat_ids)
        self.blocked = set(blocked)
        self.rows = {}  # (chat_id, date) -> dict
        self.next_rows = {}  # chat_id -> dict
        self.list_calls = []
        self.sent_daily = {}  # chat_id -> claim row dict

    # sent_daily claim semantics (migration 0014), in-memory.
    def ensure_sent_daily_rows(self):
        for cid in self.chat_ids:
            self.sent_daily.setdefault(cid, {
                "chat_id": cid, "last_sent_at": None,
                "status": None, "claimed_at": None,
                "claimed_by": None, "failed_count": 0,
            })

    def claim_sent_daily(self, *, exclude_chat_ids=(), now,
                         claimed_by=""):
        self.ensure_sent_daily_rows()
        naive = now.replace(tzinfo=None)
        for cid in sorted(self.sent_daily):
            row = self.sent_daily[cid]
            if cid in self.blocked or cid in set(exclude_chat_ids):
                continue
            if row["status"] == "processing" and not (
                    row["claimed_at"] is None
                    or row["claimed_at"] < naive - timedelta(minutes=15)):
                continue
            if row["status"] not in (None, "processing"):
                continue
            if row["last_sent_at"] is not None and not (
                    row["last_sent_at"] < naive - timedelta(hours=23)):
                continue
            if row["failed_count"] >= 30:
                continue
            row["status"] = "processing"
            row["claimed_at"] = naive
            row["claimed_by"] = claimed_by
            return {"chat_id": cid,
                    "failed_count": row["failed_count"]}
        return None

    def mark_sent_daily_success(self, chat_id, anchor):
        row = self.sent_daily[chat_id]
        row.update(status=None, claimed_at=None, claimed_by=None,
                   failed_count=0,
                   last_sent_at=anchor.replace(tzinfo=None))

    def mark_sent_daily_failed(self, chat_id, *, park=False):
        row = self.sent_daily[chat_id]
        row.update(status=None, claimed_at=None, claimed_by=None,
                   failed_count=30 if park
                   else row["failed_count"] + 1)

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


    def get_next_exercise(self, chat_id):
        row = self.next_rows.get(chat_id)
        return dict(row) if row else None

    def save_next_exercise(self, chat_id, exercise_text,
                           pending_context=None):
        self.next_rows[chat_id] = {
            "chat_id": chat_id, "exercise_text": exercise_text,
            "pending_context": pending_context,
            "status": "ready", "error_message": None,
        }

    def clear_next_exercise(self, chat_id):
        self.next_rows.pop(chat_id, None)

    def mark_next_exercise_failed(self, chat_id, error=None):
        row = self.next_rows.get(chat_id)
        if row and row["status"] == "ready":
            return
        self.next_rows[chat_id] = {
            "chat_id": chat_id, "exercise_text": None,
            "pending_context": None, "status": "failed",
            "error_message": error,
        }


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


    def test_next_exercise_sql(self):
        storage, pool = self._storage(results=[[
            ("ESERCIZIO", "PENDING", "ready", None),
        ]])
        row = storage.get_next_exercise(7)
        self.assertEqual(row["exercise_text"], "ESERCIZIO")
        self.assertIn("FROM next_exercise", pool.calls[0][0])
        storage.save_next_exercise(7, "ES", pending_context="P")
        sql, params = pool.calls[1]
        self.assertIn("MERGE INTO next_exercise", sql)
        self.assertEqual(params["exercise_text"], "ES")
        storage.clear_next_exercise(7)
        self.assertIn("DELETE FROM next_exercise", pool.calls[2][0])
        storage.mark_next_exercise_failed(7, error="x" * 3000)
        sql, params = pool.calls[3]
        self.assertIn("WHERE d.status <> 'ready'", sql)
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
            "MORNING_TIME", "PREGEN_CHUNK_SIZE", "TIMEZONE",
        )):
            self.skipTest("env overrides present")
        self.assertEqual(settings.morning_time, (7, 0))
        self.assertEqual(settings.pregen_chunk_size, 50)
        self.assertFalse(hasattr(settings, "pregenerate_time"))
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
        self.statuses = {}
        self.current_exercise = {}
        self.abandoned_lessons = []
        self.conversation_history = {}

    def get_context(self, chat_id=None):
        return self.contexts.get(
            chat_id, f"Parole A1:\n- der Hund — il cane (user {chat_id})")

    def get_user_level(self, chat_id=None):
        return "A1"

    def list_lesson_chapters(self, chat_id, level):
        # FAILME in a title reaches the exercise prompt, so
        # gemini_fake raises: failure injection for tests.
        ctx = self.contexts.get(chat_id, "")
        title = "FAILME" if "FAILME" in ctx else "Il dativo"
        return [{"title_it": title}]

    def get_last_word_of_day(self, chat_id=None):
        return self.last_word.get(chat_id)

    def set_last_word_of_day(self, word, date_str, chat_id=None):
        self.events.append(("set_last_word", chat_id, word))
        self.last_word[chat_id] = (word, date_str)

    def update_exercise(self, text, chat_id=None):
        self.events.append(("update_exercise", chat_id, text))
        self.current_exercise[chat_id] = text

    def get_exercise(self, chat_id=None):
        return self.current_exercise.get(chat_id, "")

    def get_user_status(self, chat_id):
        return self.statuses.get(chat_id, "")

    def set_user_status(self, chat_id, status):
        self.events.append(("set_status", chat_id, status))
        self.statuses[chat_id] = status

    def abandon_lesson_sessions(self, chat_id):
        self.abandoned_lessons.append(chat_id)

    def set_conversation_history(self, chat_id, history):
        self.conversation_history[chat_id] = list(history)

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


def gemini_fake(exercise=(
        "Il cane (der Hund) dorme (schlafen) nella casa "
        "(das Haus) grande (groß). ESERCIZIO FRESCO")):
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
        self.markups = []
        def _send(chat_id, text, **kw):
            self.events.append(("send", chat_id, text))
            self.markups.append(kw.get("reply_markup"))
        self.fake_bot.send_message.side_effect = _send
        def _send_rich(chat_id, rich_message, **kw):
            html = getattr(rich_message, "html", None)
            if html is None:
                html = rich_message.kwargs.get("html", "")
            self.events.append(("send", chat_id, html))
            self.markups.append(kw.get("reply_markup"))
        self.fake_bot.send_rich_message.side_effect = _send_rich
        self.storage = BotFakeStorage(events=self.events)
        self.gemini = gemini_fake()
        from types import SimpleNamespace
        import services.exercise_format as exercise_format
        self._patches = [
            patch.object(
                exercise_format, "InputRichMessage",
                lambda html: SimpleNamespace(html=html)),
            patch.object(bot_module, "bot", self.fake_bot),
            patch.object(bot_module, "storage_service", self.storage),
            patch.object(bot_module, "gemini_service", self.gemini),
            patch.object(bot_module, "access_service", MagicMock()),
            patch.object(
                bot_module, "ensure_next_exercise_async",
                side_effect=lambda chat_id: self.events.append(
                    ("ensure_next", chat_id)) or True),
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
    def test_next_exercise_served_instantly_word_separate_replenish(self):
        self.storage.chat_ids = [1]
        self.storage.save_next_exercise(
            1, "ESERCIZIO PRONTO", pending_context="NUOVE PAROLE")
        self.events.clear()
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_pregenerated"], 1)
        texts = self.sent_texts(1)
        self.assertIn("PAROLA DEL GIORNO TESTO", texts[0])
        self.assertIn("ESERCIZIO PRONTO", texts[1])
        # Exercise itself was not regenerated: only word calls.
        prompts = [c.args[0] for c in
                   self.gemini.generate_content.call_args_list]
        self.assertTrue(all("Parola" in p or "parola" in p
                            for p in prompts))
        # Slot cleared, following exercise queued; legacy
        # pending_context must NOT pollute personal context.
        self.assertNotIn(1, self.storage.next_rows)
        self.assertIn(("ensure_next", 1), self.events)
        self.assertNotIn(
            ("update_context", 1, "NUOVE PAROLE"), self.events)

    def test_legacy_ready_row_transition(self):
        self.storage.chat_ids = [1]
        self.storage.save_pregenerated(
            1, TODAY, "ESERCIZIO LEGACY",
            word="die Wolke", word_message="PAROLA LEGACY")
        self.events.clear()
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_pregenerated"], 1)
        self.gemini.generate_content.assert_not_called()
        self.assertEqual(self.storage.rows[(1, TODAY)]["status"], "sent")
        self.assertIn(("ensure_next", 1), self.events)

    def test_missing_slot_fallback_generates_and_sends(self):
        self.storage.chat_ids = [1]
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["sent_fallback"], 1)
        texts = self.sent_texts(1)
        self.assertIn("PAROLA DEL GIORNO TESTO", texts[0])
        self.assertIn("ESERCIZIO FRESCO", texts[1])
        self.assertIn(("ensure_next", 1), self.events)

    def test_failed_slot_fallback_and_failure_isolation(self):
        self.storage.chat_ids = [1, 2]
        self.storage.contexts[1] = "FAILME context"
        self.storage.mark_next_exercise_failed(1, error="quota")
        self.storage.save_next_exercise(2, "ESERCIZIO DUE")
        self.events.clear()
        stats = self.bot_module.run_morning_send_all(
            now=datetime(2026, 12, 15, 7, 0))
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["sent_pregenerated"], 1)
        self.assertTrue(any("traduzione" in t for t in self.sent_texts(1)))
        self.assertTrue(any("ESERCIZIO DUE" in t
                            for t in self.sent_texts(2)))

    def test_already_sent_today_not_eligible(self):
        self.storage.chat_ids = [1]
        self.storage.ensure_sent_daily_rows()
        self.storage.sent_daily[1]["last_sent_at"] = datetime(
            2026, 12, 15, 7, 0)
        stats = self.bot_module.run_morning_send_all(
            catch_up=True, now=datetime(2026, 12, 15, 8, 0))
        self.assertEqual(stats["total"], 0)
        self.assertEqual(self.sent_texts(), [])


class TestTraduzione(BotTestCase):
    def test_traduzione_consumes_ready_and_replenishes(self):
        self.storage.save_next_exercise(1, "ESERCIZIO PRONTO")
        self.events.clear()
        self.bot_module.run_morning_task(chat_id=1, is_auto=False)
        texts = self.sent_texts(1)
        self.assertIn("ESERCIZIO PRONTO", texts[0])
        self.gemini.generate_content.assert_not_called()
        self.assertNotIn(1, self.storage.next_rows)
        self.assertIn(("ensure_next", 1), self.events)

    def test_traduzione_new_user_fallback_then_queues_next(self):
        self.bot_module.run_morning_task(chat_id=9, is_auto=False)
        texts = self.sent_texts(9)
        self.assertIn("ESERCIZIO FRESCO", texts[0])
        self.assertIn(("ensure_next", 9), self.events)

    def test_traduzione_generation_failure_visible_not_empty(self):
        self.storage.contexts[1] = "FAILME context"
        self.bot_module.run_morning_task(chat_id=1, is_auto=False)
        texts = self.sent_texts(1)
        self.assertEqual(len(texts), 1)
        self.assertIn("traduzione", texts[0])


class TestEnsureNextAsync(BotTestCase):
    def test_generate_and_store_next(self):
        self.bot_module._generate_and_store_next(1)
        row = self.storage.next_rows[1]
        self.assertEqual(row["status"], "ready")
        from services.exercise_format import parse_stored_exercise
        payload = parse_stored_exercise(row["exercise_text"])
        self.assertEqual(
            payload["italian_text"],
            "Il cane dorme nella casa grande. ESERCIZIO FRESCO")
        self.assertEqual(
            [e["german"] for e in payload["glossary"]],
            ["der Hund", "schlafen", "das Haus", "groß"])
        # No word generation for the stored next exercise.
        prompts = [c.args[0] for c in
                   self.gemini.generate_content.call_args_list]
        self.assertEqual(len(prompts), 1)

    def test_ready_slot_not_regenerated(self):
        self.storage.save_next_exercise(1, "GIA PRONTO")
        self.bot_module._generate_and_store_next(1)
        self.gemini.generate_content.assert_not_called()
        self.assertEqual(
            self.storage.next_rows[1]["exercise_text"], "GIA PRONTO")

    def test_failure_recorded_and_retryable(self):
        self.storage.contexts[1] = "FAILME context"
        self.bot_module._generate_and_store_next(1)
        self.assertEqual(self.storage.next_rows[1]["status"], "failed")
        self.storage.contexts[1] = "Parole A1: der Hund"
        self.bot_module._generate_and_store_next(1)
        self.assertEqual(self.storage.next_rows[1]["status"], "ready")

    def test_duplicate_guard_one_inflight(self):
        # Unpatch only the ensure recorder: real function,
        # fake storage/bot/gemini stay patched.
        for p in self._patches:
            if getattr(p, "attribute", None) == \
                    "ensure_next_exercise_async":
                p.stop()
                self.addCleanup(p.start)
        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_generate(chat_id, **kw):
            calls.append(chat_id)
            started.set()
            release.wait(5)
            return self.bot_module.DailyContent(
                exercise_text="ESERCIZIO LENTO")

        with patch.object(self.bot_module, "generate_daily_content",
                          side_effect=slow_generate):
            self.assertTrue(
                self.bot_module.ensure_next_exercise_async(1))
            self.assertTrue(started.wait(5))
            self.assertFalse(
                self.bot_module.ensure_next_exercise_async(1))
            release.set()
            for _ in range(100):
                if 1 in self.storage.next_rows:
                    break
                time.sleep(0.02)
        self.assertEqual(calls, [1])
        from services.exercise_format import parse_stored_exercise
        self.assertEqual(
            parse_stored_exercise(
                self.storage.next_rows[1]["exercise_text"]
            )["italian_text"],
            "ESERCIZIO LENTO")


class TestCorrectionNoPdf(unittest.TestCase):
    def test_correction_sends_no_pdf_and_triggers_next(self):
        from handlers.telegram import handle_student_solution
        bot = MagicMock()
        storage = MagicMock()
        storage.get_exercise.return_value = "ESERCIZIO"
        storage.get_user_level.return_value = "A2"
        gemini = MagicMock()
        gemini.generate_content.return_value = "CORREZIONE"
        triggered = []
        with patch("handlers.telegram.get_streak",
                   return_value=(1, 1)), \
             patch("handlers.telegram.save_last_run_date"), \
             patch("handlers.telegram.update_progress_card"):
            handle_student_solution(
                bot, 1, "mia soluzione", storage, gemini,
                on_correction_done=triggered.append)
        bot.send_document.assert_not_called()
        # Exactly one Gemini call: the correction. No PDF guide.
        self.assertEqual(gemini.generate_content.call_count, 1)
        self.assertEqual(triggered, [1])


class TestSchedulerAndCatchUp(BotTestCase):
    def test_no_midnight_pool_job_sweeper_only(self):
        # Word queue refills from serving traffic; no midnight
        # job and no 04:00 pre-generation remain.
        scheduler = MagicMock()
        self.bot_module.schedule_daily_jobs(scheduler)
        calls = scheduler.add_job.call_args_list
        self.assertEqual(len(calls), 2)
        by_id = {c.kwargs["id"]: c for c in calls}
        self.assertNotIn("word_pool_midnight", by_id)
        cleanup = by_id["processed_updates_cleanup"]
        self.assertEqual(
            (cleanup.kwargs["hour"], cleanup.kwargs["minute"]),
            (3, 30))
        sweeper = by_id["sent_daily_sweeper"]
        # Cron minutes 0,30: restart time must not shift the
        # sweeper phase and delay the 07:00 morning send.
        self.assertEqual(sweeper.args[1], "cron")
        self.assertEqual(sweeper.kwargs["minute"], "0,30")

if __name__ == "__main__":
    unittest.main()
