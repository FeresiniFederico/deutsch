"""
Tests: shared word queue storage (migration 0025).

The refill lease lives on the single word_queue_state row and
is decided by claim age alone (binding a read-back timestamp
never compares equal in Oracle -- verified live 2026-12-21).
The served counter only advances while a fresh row exists.
"""
import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.oracle_storage import OracleStorage


class TestOracleWordQueue(unittest.TestCase):
    def _storage(self):
        return OracleStorage(pool_factory=lambda: MagicMock())

    def test_refill_claim_age_condition_only(self):
        storage = self._storage()
        calls = []
        storage._write = lambda sql, params: calls.append(
            (sql, params)) or 1
        self.assertTrue(storage.claim_word_queue_refill("ff-2"))
        sql, params = calls[0]
        self.assertIn("UPDATE word_queue_state", sql)
        self.assertIn("refill_claimed_at IS NULL", sql)
        self.assertIn("NUMTODSINTERVAL(10, 'MINUTE')", sql)
        self.assertNotIn("old_claimed_at", sql)
        self.assertEqual(params["claimed_by"], "ff-2")

    def test_refill_claim_fresh_lease_skips(self):
        storage = self._storage()
        storage._write = lambda sql, params: 0
        self.assertFalse(storage.claim_word_queue_refill("ff-2"))

    def test_status_remaining(self):
        storage = self._storage()
        storage._query_one = lambda sql, params: (80, 100, 180)
        self.assertEqual(storage.get_word_queue_status(), {
            "counter": 80, "max_id": 100, "remaining": 20,
            "total": 180,
        })

    def test_prune_keeps_reservoir_behind_counter(self):
        storage = self._storage()
        calls = []
        storage._write = lambda sql, params: calls.append(
            (sql, params)) or 42
        self.assertEqual(storage.prune_word_queue(100), 42)
        sql, params = calls[0]
        self.assertIn("DELETE FROM word_queue", sql)
        self.assertIn("served_counter", sql)
        self.assertEqual(params["keep_behind"], 100)

    def test_reservoir_random_row(self):
        storage = self._storage()
        seen = {}

        def query(sql, params):
            seen["sql"] = sql
            return (7, "der Hund", "MSG")

        storage._query_one = query
        entry = storage.take_reservoir_queue_word()
        self.assertEqual(entry["word"], "der Hund")
        self.assertIn("DBMS_RANDOM.VALUE", seen["sql"])

    def test_take_next_sql_never_passes_end(self):
        import inspect
        source = inspect.getsource(
            OracleStorage.take_next_queue_word)
        self.assertIn("served_counter < ", source)
        self.assertIn("MAX(id)", source)
        self.assertIn("RETURNING served_counter", source)

    def test_migration_0025_shape(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "migrations", "0025_word_queue.sql")
        with open(path) as f:
            sql = f.read()
        self.assertIn("CREATE TABLE word_queue", sql)
        self.assertIn("CREATE TABLE word_queue_state", sql)
        self.assertIn("served_counter", sql)
        self.assertIn("0025_word_queue", sql)
        self.assertIn("GRANT SELECT, INSERT, UPDATE, DELETE "
                      "ON word_queue TO deutsch_app", sql)


if __name__ == "__main__":
    unittest.main()
