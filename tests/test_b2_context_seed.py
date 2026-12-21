"""Migration 0023: B2 common word list seed.

The live B2 row held only the 'TBD:' placeholder, so /context
showed no B2 words. The migration embeds the authored list
and writes it only over a missing/empty/placeholder row, so
re-applying never overwrites a list edited in the DB.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from handlers.flashcards import parse_word_list

MIGRATION = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "db", "migrations", "0023_b2_context.sql")


def _embedded_list(sql: str) -> str:
    match = re.search(r"v_list CLOB := '(.*)';\n  n NUMBER;",
                      sql, re.DOTALL)
    assert match, "embedded B2 list not found in migration"
    return match.group(1).replace("''", "'")


class TestB2ContextSeed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(MIGRATION, encoding="utf-8") as fh:
            cls.sql = fh.read()
        cls.word_list = _embedded_list(cls.sql)

    def test_list_is_240_parseable_entries_no_placeholder(self):
        self.assertNotIn("TBD:", self.word_list)
        entries = parse_word_list(self.word_list)
        self.assertEqual(len(entries), 240)
        german = [e["back"].casefold() for e in entries]
        self.assertEqual(len(set(german)), 240)

    def test_only_placeholder_row_is_overwritten(self):
        self.assertIn("context_text LIKE 'TBD:%'", self.sql)
        self.assertIn("0023_b2_context", self.sql)
        # No unconditional UPDATE of the B2 list.
        self.assertNotRegex(
            self.sql,
            r"UPDATE context_levels\s+SET context_text = v_list\s+"
            r"WHERE level_code = 'B2';")


if __name__ == "__main__":
    unittest.main()
