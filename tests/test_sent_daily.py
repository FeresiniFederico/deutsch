"""
Tests: sent_daily sweeper (migration 0014).

Atomic per-user claims so two instances never send the same
user, exclude-attempted-this-run retries, stale processing
lease, anchored last_sent_at (late success does not push
tomorrow), word failure ignored / exercise failure counted,
Telegram 403 park, blocked exclusion, Oracle SQL shape.
"""
import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from services.oracle_storage import OracleStorage
from tests.test_daily_pregen import (
    BotTestCase, FakePregenStorage, RecordingPool,
)

NOW = datetime(2026, 12, 15, 7, 0)


class TestClaimSemantics(unittest.TestCase):
    def _storage(self, ids=(1, 2), blocked=()):
        storage = FakePregenStorage(list(ids), blocked=set(blocked))
        storage.ensure_sent_daily_rows()
        return storage

    def test_double_claim_disjoint(self):
        storage = self._storage()
        first = storage.claim_sent_daily(now=NOW, claimed_by="a")
        second = storage.claim_sent_daily(now=NOW, claimed_by="b")
        third = storage.claim_sent_daily(now=NOW, claimed_by="a")
        self.assertEqual(
            {first["chat_id"], second["chat_id"]}, {1, 2})
        self.assertIsNone(third)

    def test_exclude_attempted_this_run(self):
        storage = self._storage(ids=(1,))
        claim = storage.claim_sent_daily(now=NOW)
        storage.mark_sent_daily_failed(claim["chat_id"])
        # Same run: excluded even though eligible again.
        self.assertIsNone(storage.claim_sent_daily(
            exclude_chat_ids={1}, now=NOW))
        # Next sweep retries it.
        retry = storage.claim_sent_daily(
            now=NOW + timedelta(minutes=30))
        self.assertEqual(retry["chat_id"], 1)
        self.assertEqual(retry["failed_count"], 1)

    def test_stale_lease_reclaim_fresh_not(self):
        storage = self._storage(ids=(1,))
        storage.claim_sent_daily(now=NOW, claimed_by="dead")
        self.assertIsNone(storage.claim_sent_daily(
            now=NOW + timedelta(minutes=14)))
        reclaim = storage.claim_sent_daily(
            now=NOW + timedelta(minutes=16), claimed_by="alive")
        self.assertEqual(reclaim["chat_id"], 1)

    def test_eligibility_23h_failed30_blocked(self):
        storage = self._storage(ids=(1, 2, 3), blocked={3})
        storage.sent_daily[1]["last_sent_at"] = NOW - timedelta(hours=22)
        storage.sent_daily[2]["failed_count"] = 30
        self.assertIsNone(storage.claim_sent_daily(now=NOW))
        storage.sent_daily[1]["last_sent_at"] = NOW - timedelta(hours=23, minutes=1)
        self.assertEqual(
            storage.claim_sent_daily(now=NOW)["chat_id"], 1)


class TestSweeper(BotTestCase):
    def test_before_morning_no_send(self):
        self.storage.chat_ids = [1]
        stats = self.bot_module.run_sent_daily_sweeper(
            now=datetime(2026, 12, 15, 6, 30))
        self.assertEqual(stats["skipped_before_morning"], 1)
        self.assertEqual(self.sent_texts(), [])

    def test_anchor_late_success_next_day_eligible(self):
        self.storage.chat_ids = [1]
        self.storage.save_next_exercise(1, "ESERCIZIO PRONTO")
        stats = self.bot_module.run_sent_daily_sweeper(
            now=datetime(2026, 12, 15, 10, 30))
        self.assertEqual(stats["sent_pregenerated"], 1)
        row = self.storage.sent_daily[1]
        # Anchored to scheduled 07:00, not 10:30 success time.
        self.assertEqual(
            row["last_sent_at"], datetime(2026, 12, 15, 7, 0))
        self.assertEqual(row["failed_count"], 0)
        self.assertIsNone(row["status"])
        # Next day 07:00 sweep can claim again (>23h from anchor).
        self.storage.save_next_exercise(1, "ESERCIZIO DOMANI")
        stats = self.bot_module.run_sent_daily_sweeper(
            now=datetime(2026, 12, 16, 7, 0))
        self.assertEqual(stats["sent_pregenerated"], 1)

    def test_failure_once_per_run_retry_next_sweep(self):
        self.storage.chat_ids = [1]
        self.storage.contexts[1] = "FAILME context"
        stats = self.bot_module.run_sent_daily_sweeper(now=NOW)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["total"], 1)  # not 30 tight retries
        self.assertEqual(self.storage.sent_daily[1]["failed_count"], 1)
        self.assertIsNone(self.storage.sent_daily[1]["status"])
        stats = self.bot_module.run_sent_daily_sweeper(
            now=NOW + timedelta(minutes=30))
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(self.storage.sent_daily[1]["failed_count"], 2)

    def test_word_failure_exercise_success_counts_success(self):
        self.storage.chat_ids = [1]
        self.storage.save_next_exercise(1, "ESERCIZIO PRONTO")
        self.storage.ensure_sent_daily_rows()
        self.storage.sent_daily[1]["failed_count"] = 3

        def send(chat_id, text, **kw):
            if "PAROLA" in text:
                raise RuntimeError("word send down")
            self.events.append(("send", chat_id, text))

        self.fake_bot.send_message.side_effect = send
        with patch.object(
                self.bot_module, "generate_word_of_day",
                return_value=("die Wolke", "PAROLA DEL GIORNO")):
            stats = self.bot_module.run_sent_daily_sweeper(now=NOW)
        self.assertEqual(stats["sent_pregenerated"], 1)
        self.assertEqual(stats["failed"], 0)
        row = self.storage.sent_daily[1]
        self.assertEqual(row["failed_count"], 0)
        self.assertEqual(
            row["last_sent_at"], datetime(2026, 12, 15, 7, 0))

    def test_telegram_403_parks_row(self):
        self.storage.chat_ids = [1]
        self.storage.save_next_exercise(1, "ESERCIZIO PRONTO")

        def send(chat_id, text, **kw):
            if "ESERCIZIO PRONTO" in text:
                raise RuntimeError(
                    "403 Forbidden: bot was blocked by the user")
            self.events.append(("send", chat_id, text))

        self.fake_bot.send_message.side_effect = send
        def send_rich(chat_id, rich_message, **kw):
            html = getattr(rich_message, "html", "")
            send(chat_id, html, **kw)
        self.fake_bot.send_rich_message.side_effect = send_rich
        with patch.object(
                self.bot_module, "generate_word_of_day",
                return_value=(None, None)):
            stats = self.bot_module.run_sent_daily_sweeper(now=NOW)
        self.assertEqual(stats["failed_403"], 1)
        self.assertEqual(stats["parked"], 1)
        self.assertEqual(self.storage.sent_daily[1]["failed_count"], 30)
        # Parked: never claimed again.
        stats = self.bot_module.run_sent_daily_sweeper(
            now=NOW + timedelta(days=1))
        self.assertEqual(stats["total"], 0)


    # -- Morning send by current mode status -------------------
    def _morning(self, status):
        self.storage.chat_ids = [1]
        self.storage.statuses[1] = status
        self.storage.conversation_history[1] = [
            {"role": "user", "text": "Hallo"}]
        self.storage.save_next_exercise(1, "ESERCIZIO PRONTO")
        self.events.clear()
        self.markups.clear()
        with patch.object(
                self.bot_module, "traduzione_keyboard",
                return_value="TRADUZIONE_KB"), patch.object(
                self.bot_module, "comincia_traduzione_markup",
                return_value="COMINCIA_KB"):
            stats = self.bot_module.run_sent_daily_sweeper(now=NOW)
        self.assertEqual(stats["sent_pregenerated"], 1)
        texts = self.sent_texts(1)
        # Word of the day first, exercise second, in every mode.
        self.assertIn("PAROLA DEL GIORNO TESTO", texts[0])
        self.assertIn("ESERCIZIO PRONTO", texts[1])
        # Stored as current exercise: Comincia/traduzione
        # resends exactly this one.
        from services.exercise_format import parse_stored_exercise
        self.assertEqual(
            parse_stored_exercise(
                self.storage.current_exercise[1])["italian_text"],
            "ESERCIZIO PRONTO")
        return texts

    def test_morning_idle_becomes_traduzione(self):
        self._morning("")
        self.assertEqual(self.storage.statuses[1], "TRADUZIONE")
        # Keyboard rides on the exercise message itself,
        # with the short German sign-off below the text.
        self.assertIn("TRADUZIONE_KB", self.markups)
        texts = self.sent_texts(1)
        self.assertIn("Gute Übersetzung!", texts[1])
        self.assertFalse(any("Rispondi con la tua soluzione" in t
                             for t in texts))

    def test_morning_traduzione_unchanged(self):
        self._morning("TRADUZIONE")
        self.assertEqual(self.storage.statuses[1], "TRADUZIONE")
        self.assertIn("TRADUZIONE_KB", self.markups)

    def test_morning_conversation_keeps_mode_comincia_button(self):
        texts = self._morning("CONVERSATION")
        self.assertEqual(self.storage.statuses[1], "CONVERSATION")
        # History not cleared, no traduzione prompt/keyboard.
        self.assertEqual(
            self.storage.conversation_history[1],
            [{"role": "user", "text": "Hallo"}])
        self.assertFalse(any("Traduco dopo" in t for t in texts))
        # Inline Comincia traduzione button rides on the
        # exercise message (existing ux:traduzione callback).
        self.assertIn("COMINCIA_KB", self.markups)
        self.assertNotIn("TRADUZIONE_KB", self.markups)

    def test_morning_lezioni_keeps_mode_comincia_button(self):
        texts = self._morning("LEZIONI")
        self.assertEqual(self.storage.statuses[1], "LEZIONI")
        self.assertEqual(self.storage.abandoned_lessons, [])
        self.assertFalse(any("Traduco dopo" in t for t in texts))
        self.assertIn("COMINCIA_KB", self.markups)
        self.assertNotIn("TRADUZIONE_KB", self.markups)

class TestOracleSentDailySql(unittest.TestCase):
    def _storage(self, results=()):
        pool = RecordingPool(results)
        return OracleStorage(pool_factory=lambda: pool), pool

    def test_claim_sql_skip_locked_eligibility_exclude(self):
        storage, pool = self._storage(results=[[(7, 2)], []])
        claim = storage.claim_sent_daily(
            exclude_chat_ids={3, 4}, now=NOW, claimed_by="ff-1")
        self.assertEqual(claim, {"chat_id": 7, "failed_count": 2})
        sql, params = pool.calls[0]
        self.assertIn("FOR UPDATE OF sd.chat_id SKIP LOCKED", sql)
        self.assertIn("COALESCE(u.tier, 'free') <> 'blocked'", sql)
        self.assertIn("sd.failed_count < 30", sql)
        self.assertIn("sd.last_sent_at < :cutoff", sql)
        self.assertIn("sd.claimed_at < :lease_cutoff", sql)
        self.assertIn("NOT IN (:excl_0, :excl_1)", sql)
        self.assertEqual(
            params["cutoff"], NOW - timedelta(hours=23))
        self.assertEqual(
            params["lease_cutoff"], NOW - timedelta(minutes=15))
        update_sql, update_params = pool.calls[1]
        self.assertIn("status = 'processing'", update_sql)
        self.assertEqual(update_params["claimed_by"], "ff-1")

    def test_claim_none_and_mark_shapes(self):
        storage, pool = self._storage(results=[[]])
        self.assertIsNone(storage.claim_sent_daily(now=NOW))
        storage.mark_sent_daily_success(7, NOW)
        sql, params = pool.calls[1]
        self.assertIn("last_sent_at = :anchor", sql)
        self.assertIn("failed_count = 0", sql)
        self.assertEqual(params["anchor"], NOW)
        storage.mark_sent_daily_failed(7)
        sql, params = pool.calls[2]
        self.assertIn("failed_count + 1", sql)
        self.assertEqual(params["park"], 0)
        storage.mark_sent_daily_failed(7, park=True)
        self.assertEqual(pool.calls[3][1]["park"], 1)
        storage.ensure_sent_daily_rows()
        self.assertIn("INSERT INTO sent_daily", pool.calls[4][0])
        self.assertTrue(storage.supports_sent_daily)


if __name__ == "__main__":
    unittest.main()
