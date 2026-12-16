"""
Tests: webhook DB dedupe (migration 0015, Option A).

Atomic processed_updates PK insert before processing so a
Telegram retry landing on the other instance is dropped;
in-memory guard in front; DB failure falls back to in-memory
with a critical log; 7-day cleanup; Oracle SQL shape.
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.oracle_storage import OracleStorage, _is_unique_violation
from services.telegram_webhook import (
    SECRET_HEADER,
    DatabaseDuplicateGuard,
    TelegramWebhook,
)
from tests.test_daily_pregen import RecordingPool

SECRET = "test-secret_123"
UPDATE = {"update_id": 424242, "message": {"text": "ancora"}}


class FakeProcessedUpdates:
    """Shared 'table' two instance guards insert into."""

    def __init__(self):
        self.ids = set()
        self.calls = 0

    def record_if_new(self, update_id):
        self.calls += 1
        if update_id in self.ids:
            return False
        self.ids.add(update_id)
        return True


class TestDatabaseDuplicateGuard(unittest.TestCase):
    def test_cross_instance_duplicate_dropped(self):
        table = FakeProcessedUpdates()
        instance_a = DatabaseDuplicateGuard(table.record_if_new)
        instance_b = DatabaseDuplicateGuard(table.record_if_new)
        self.assertFalse(instance_a.is_duplicate(1))
        # Retry lands on the other instance: DB says duplicate.
        self.assertTrue(instance_b.is_duplicate(1))
        self.assertFalse(instance_b.is_duplicate(2))

    def test_same_instance_retry_costs_no_db_query(self):
        table = FakeProcessedUpdates()
        guard = DatabaseDuplicateGuard(table.record_if_new)
        self.assertFalse(guard.is_duplicate(1))
        self.assertTrue(guard.is_duplicate(1))
        self.assertEqual(table.calls, 1)

    def test_db_failure_falls_back_to_memory_critical_log(self):
        def broken(update_id):
            raise RuntimeError("ORA-12541: no listener")

        guard = DatabaseDuplicateGuard(broken)
        with self.assertLogs(
            "deutsch_bot.telegram_webhook", level="CRITICAL"
        ):
            self.assertFalse(guard.is_duplicate(1))
        # In-memory guard still protects this instance.
        self.assertTrue(guard.is_duplicate(1))

    def test_webhook_duplicate_answers_200_dispatches_once(self):
        table = FakeProcessedUpdates()
        dispatch_a, dispatch_b = MagicMock(), MagicMock()
        webhook_a = TelegramWebhook(
            secret=SECRET, dispatch=dispatch_a,
            guard=DatabaseDuplicateGuard(table.record_if_new),
        )
        webhook_b = TelegramWebhook(
            secret=SECRET, dispatch=dispatch_b,
            guard=DatabaseDuplicateGuard(table.record_if_new),
        )
        body = json.dumps(UPDATE).encode()
        first, _ = webhook_a.handle({SECRET_HEADER: SECRET}, body)
        second, second_body = webhook_b.handle(
            {SECRET_HEADER: SECRET}, body)
        self.assertEqual((first, second), (200, 200))
        self.assertTrue(json.loads(second_body)["duplicate"])
        dispatch_a.assert_called_once()
        dispatch_b.assert_not_called()


class TestUniqueViolationDetection(unittest.TestCase):
    def test_oracledb_error_code(self):
        exc = Exception(SimpleNamespace(code=1))
        self.assertTrue(_is_unique_violation(exc))

    def test_message_fallback(self):
        self.assertTrue(_is_unique_violation(
            RuntimeError("ORA-00001: unique constraint violated")))
        self.assertFalse(_is_unique_violation(
            RuntimeError("ORA-12541: no listener")))


class TestOracleProcessedUpdatesSql(unittest.TestCase):
    def _storage(self, results=()):
        pool = RecordingPool(results)
        return OracleStorage(pool_factory=lambda: pool), pool

    def test_record_insert_shape_and_support_flag(self):
        storage, pool = self._storage()
        self.assertTrue(storage.supports_processed_updates)
        self.assertTrue(storage.record_update_if_new(424242))
        sql, params = pool.calls[0]
        self.assertIn("INSERT INTO processed_updates", sql)
        self.assertEqual(params, {"update_id": 424242})

    def test_record_duplicate_returns_false_other_errors_raise(self):
        storage, _ = self._storage()

        def duplicate_write(sql, params):
            raise RuntimeError("ORA-00001: unique constraint violated")

        storage._write = duplicate_write
        self.assertFalse(storage.record_update_if_new(1))

        def broken_write(sql, params):
            raise RuntimeError("ORA-12541: no listener")

        storage._write = broken_write
        with self.assertRaises(RuntimeError):
            storage.record_update_if_new(2)

    def test_cleanup_delete_shape(self):
        storage, pool = self._storage()
        storage.cleanup_processed_updates(days=7)
        sql, params = pool.calls[0]
        self.assertIn("DELETE FROM processed_updates", sql)
        self.assertIn("received_at <", sql)
        self.assertEqual(params, {"days": 7})


if __name__ == "__main__":
    unittest.main()
