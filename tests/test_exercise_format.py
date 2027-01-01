"""Structured exercise payload: storage, rich table, fallback."""
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from services import exercise_format
from services.exercise_format import (
    exercise_context_text,
    parse_exercise_payload,
    parse_stored_exercise,
    render_exercise_plain,
    render_exercise_rich_html,
    send_exercise,
    serialize_exercise_payload,
)

PAYLOAD = {
    "italian_text": "Il cane <dorme> nella casa grande.",
    "glossary": [
        {"italian": "cane", "german": "der Hund", "kind": "noun"},
        {"italian": "dorme", "german": "schlafen", "kind": "verb"},
        {"italian": "casa", "german": "das Haus", "kind": "noun"},
        {"italian": "grande", "german": "groß", "kind": "adjective"},
    ],
}


class TestPayloadStorage(unittest.TestCase):
    def test_serialize_parse_round_trip_existing_column(self):
        stored = serialize_exercise_payload(PAYLOAD)
        data = json.loads(stored)
        self.assertEqual(data["format"], "deutsch_exercise_v2")
        self.assertEqual(parse_stored_exercise(stored), PAYLOAD)

    def test_legacy_inline_glosses_converted_on_read(self):
        payload = parse_stored_exercise(
            "Il cane (der Hund) dorme (schlafen) nella casa "
            "(das Haus) grande (groß).")
        self.assertEqual(
            payload["italian_text"],
            "Il cane dorme nella casa grande.")
        self.assertEqual(
            [e["german"] for e in payload["glossary"]],
            ["der Hund", "schlafen", "das Haus", "groß"])

    def test_glossary_entries_must_occur_and_dedupe(self):
        payload = parse_exercise_payload(json.dumps({
            "italian_text": "Il cane dorme nella casa grande.",
            "glossary": PAYLOAD["glossary"] + [
                PAYLOAD["glossary"][0],
                {"italian": "gatto", "german": "die Katze",
                 "kind": "noun"},
                {"italian": "casa", "german": "<b>das Haus</b>",
                 "kind": "noun"},
            ],
        }))
        self.assertEqual(payload["glossary"], PAYLOAD["glossary"])

    def test_correction_context_clean_plus_glossary(self):
        context = exercise_context_text(PAYLOAD)
        self.assertIn(PAYLOAD["italian_text"], context)
        self.assertIn("- cane = der Hund", context)
        self.assertNotIn("deutsch_exercise_v2", context)


class TestRendering(unittest.TestCase):
    def test_rich_clean_text_expandable_table_escaped(self):
        rich = render_exercise_rich_html(PAYLOAD)
        self.assertIn("Il cane &lt;dorme&gt;", rich)
        self.assertIn("<details>", rich)
        self.assertIn("Aiuto parole (4)", rich)
        self.assertIn("<table bordered striped>", rich)
        self.assertIn("<th>Italiano</th><th>Tedesco</th>", rich)
        self.assertIn("<td>cane</td><td><b>der Hund</b></td>", rich)
        self.assertIn("Gute Übersetzung", rich)
        self.assertNotIn("(der Hund)", rich)

    def test_plain_fallback_clean_text_vocabulary_list(self):
        plain = render_exercise_plain(PAYLOAD)
        self.assertIn("Il cane <dorme> nella casa grande.", plain)
        self.assertIn("📚 Aiuto parole:", plain)
        self.assertIn("• cane — der Hund", plain)
        self.assertNotIn("(der Hund)", plain)

    def _send(self, side_effect=None):
        bot = MagicMock()
        if side_effect is not None:
            bot.send_rich_message.side_effect = side_effect
        with patch.object(
                exercise_format, "InputRichMessage",
                lambda html: SimpleNamespace(html=html)):
            send_exercise(
                bot, 7, PAYLOAD, reply_markup="KB")
        return bot

    def test_send_rich_with_keyboard(self):
        bot = self._send()
        bot.send_rich_message.assert_called_once()
        args = bot.send_rich_message.call_args
        self.assertEqual(args.args[0], 7)
        self.assertIn("<table bordered striped>", args.args[1].html)
        self.assertEqual(args.kwargs["reply_markup"], "KB")
        bot.send_message.assert_not_called()

    def test_rich_rejected_plain_fallback_with_keyboard(self):
        rejected = Exception("Bad Request: rich unsupported")
        rejected.error_code = 400
        bot = self._send(side_effect=rejected)
        bot.send_message.assert_called_once()
        args = bot.send_message.call_args
        self.assertIn("• cane — der Hund", args.args[1])
        self.assertEqual(args.kwargs["reply_markup"], "KB")

    def test_unknown_rich_failure_no_duplicate(self):
        bot = MagicMock()
        bot.send_rich_message.side_effect = RuntimeError("timeout")
        with patch.object(
                exercise_format, "InputRichMessage",
                lambda html: SimpleNamespace(html=html)):
            with self.assertRaises(RuntimeError):
                send_exercise(bot, 7, PAYLOAD)
        bot.send_message.assert_not_called()


if __name__ == "__main__":
    unittest.main()
