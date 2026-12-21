"""
Tests: midnight word-pool claim row (migration 0016).

Two instances running the midnight/startup pool job must not
both generate: the atomic claim INSERT decides, a fresh claim
skips, an expired claim (>10 min) is taken over conditionally,
and a missing table (deploy ahead of migration) falls back to
generating as before.
"""
import json
import os
import sys
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from services.oracle_storage import OracleStorage
from services.word_of_day import ensure_word_pool

TODAY = "2026-12-16"


def batch_gemini():
    import re
    gemini = MagicMock()

    def generate(prompt):
        selected = re.findall(
            r"^\d+\. \[(\w+)\] (.+?) = (.+)$",
            prompt, flags=re.MULTILINE)
        return json.dumps([
            {"german": german, "italian": italian,
             "message": f"MSG {german}"}
            for _level, german, italian in selected
        ])

    gemini.generate_content.side_effect = generate
    return gemini


class FakeClaimStorage:
    """Pool storage whose claim outcome is preset."""

    supports_word_pool = True

    def __init__(self, claim_result=True):
        self.claim_result = claim_result
        self.pool = []
        self.claims = []

    def get_level_contexts(self):
        return {
            level: "\n".join(
                f"{level}Wort{i} = parola {i}" for i in range(1, 7))
            for level in ("A1", "A2", "B1", "B2")
        }

    def get_word_pool(self, date_str):
        return list(self.pool)

    def claim_word_pool(self, date_str, claimed_by=""):
        self.claims.append((date_str, claimed_by))
        return self.claim_result

    def save_word_pool(self, date_str, entries):
        self.pool = [
            {"idx": i, "word": e["word"], "message": e["message"]}
            for i, e in enumerate(entries, start=1)
        ]


class TestEnsureWordPoolClaim(unittest.TestCase):
    def test_claim_success_generates_and_stores(self):
        storage = FakeClaimStorage(claim_result=True)
        gemini = batch_gemini()
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        self.assertEqual(len(storage.pool), 20)
        self.assertEqual(storage.claims[0][0], TODAY)
        gemini.generate_content.assert_called_once()

    def test_duplicate_claim_skips_generation(self):
        storage = FakeClaimStorage(claim_result=False)
        gemini = batch_gemini()
        self.assertFalse(ensure_word_pool(storage, gemini, TODAY))
        self.assertEqual(storage.pool, [])
        gemini.generate_content.assert_not_called()

    def test_full_pool_never_claims(self):
        storage = FakeClaimStorage(claim_result=False)
        storage.save_word_pool(TODAY, [
            {"word": f"Wort{i}", "message": f"MSG {i}"}
            for i in range(1, 21)
        ])
        gemini = batch_gemini()
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        self.assertEqual(storage.claims, [])
        gemini.generate_content.assert_not_called()


class TestOracleClaimSql(unittest.TestCase):
    def _storage(self):
        return OracleStorage(pool_factory=lambda: MagicMock())

    def test_insert_wins(self):
        storage = self._storage()
        calls = []
        storage._write = lambda sql, params: calls.append(
            (sql, params)) or 1
        self.assertTrue(storage.claim_word_pool(TODAY, "ff-1"))
        sql, params = calls[0]
        self.assertIn("INSERT INTO word_pool_claims", sql)
        self.assertEqual(params["date_str"], TODAY)
        self.assertEqual(params["claimed_by"], "ff-1")

    def test_missing_table_proceeds_without_claim(self):
        storage = self._storage()

        def missing(sql, params):
            raise RuntimeError(
                "ORA-00942: table or view does not exist")

        storage._write = missing
        with self.assertLogs(
                "services.oracle_storage", level="WARNING"):
            self.assertTrue(storage.claim_word_pool(TODAY, "ff-1"))

    def _duplicate_storage(self, takeover_rowcount):
        storage = self._storage()
        calls = []

        def write(sql, params):
            calls.append((sql, params))
            if sql.startswith("INSERT"):
                raise RuntimeError(
                    "ORA-00001: unique constraint violated")
            return takeover_rowcount

        storage._write = write
        return storage, calls

    def test_expired_claim_takeover(self):
        storage, calls = self._duplicate_storage(1)
        self.assertTrue(storage.claim_word_pool(TODAY, "ff-2"))
        sql, params = calls[1]
        self.assertIn("UPDATE word_pool_claims", sql)
        self.assertIn("NUMTODSINTERVAL(10, 'MINUTE')", sql)
        # Regression (live 2026-12-21): pinning the UPDATE to
        # the claimed_at value read back into Python matched
        # 0 rows in Oracle, so an expired claim was never
        # taken over. Age condition alone must decide.
        self.assertNotIn("old_claimed_at", sql)
        self.assertNotIn("old_claimed_at", params)

    def test_fresh_claim_no_takeover(self):
        # Conditional UPDATE matches 0 rows: claim still fresh
        # (or another rescuer won) -- this instance skips.
        storage, _ = self._duplicate_storage(0)
        self.assertFalse(storage.claim_word_pool(TODAY, "ff-2"))

    def test_other_db_errors_raise(self):
        storage = self._storage()

        def broken(sql, params):
            raise RuntimeError("ORA-12541: no listener")

        storage._write = broken
        with self.assertRaises(RuntimeError):
            storage.claim_word_pool(TODAY, "ff-1")


if __name__ == "__main__":
    unittest.main()


class TestOracleLevelContextsAndPoolSize(unittest.TestCase):
    def _storage(self):
        return OracleStorage(pool_factory=lambda: MagicMock())

    def test_get_level_contexts_raw_rows(self):
        storage = self._storage()
        storage._query_all = lambda sql, params: [
            ("A1", "der Hund = il cane"),
            ("C1", "TBD: word list to be authored."),
        ]
        self.assertEqual(storage.get_level_contexts(), {
            "A1": "der Hund = il cane",
            "C1": "TBD: word list to be authored.",
        })

    def test_take_next_wraps_over_actual_pool_size(self):
        storage = self._storage()
        storage.ensure_user = lambda chat_id: None
        writes = []
        storage._write = lambda sql, params: writes.append(
            (sql, params)) or 1
        queries = iter([(30,), (7, "Wort7", "MSG 7")])
        storage._query_one = lambda sql, params: next(queries)
        entry = storage.take_next_pool_word(123, TODAY)
        self.assertEqual(entry["word"], "Wort7")
        sql, params = writes[0]
        self.assertIn("MOD(COALESCE(word_of_day_index, 0), :pool_size)", sql)
        self.assertEqual(params["pool_size"], 30)

    def test_migration_0024_widens_pool_index(self):
        import os
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "db", "migrations", "0024_word_pool_by_level.sql")
        with open(path) as f:
            sql = f.read()
        self.assertIn("idx BETWEEN 1 AND 30", sql)
        self.assertIn("0024_word_pool_by_level", sql)
