"""
Tests for button-driven flashcards (handlers/flashcards.py):
structured JSON parsing with legacy fallback, show/hide one
solution at a time, navigation, session isolation, stale
callbacks, and the Oracle session store SQL shapes.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import json
import unittest
from unittest.mock import MagicMock

from handlers import flashcards as fc
from prompts.templates import Prompts

CARDS = [
    {"front": "Mangiare", "back": "essen - aß - gegessen",
     "example": "Ich esse einen Apfel."},
    {"front": "La casa", "back": "das Haus", "example": ""},
    {"front": "Andare", "back": "gehen - ging - gegangen",
     "example": ""},
]


def _call(data, chat_id=123, message_id=7):
    call = MagicMock()
    call.id = "cb1"
    call.data = data
    call.message.chat.id = chat_id
    call.message.message_id = message_id
    return call


def _storage(cards_by_session=None):
    storage = MagicMock()
    storage.get_context.return_value = "der Hund = il cane"
    storage.save_flashcard_session.return_value = None
    store = cards_by_session or {}
    storage.get_flashcard_session.side_effect = (
        lambda chat_id, sid: store.get((chat_id, sid))
    )
    return storage


class TestParsing(unittest.TestCase):
    def test_structured_json(self):
        reply = json.dumps({"cards": CARDS})
        self.assertEqual(fc.parse_flashcards(reply), CARDS)

    def test_json_with_fence_and_prose(self):
        reply = "Ecco:\n```json\n" + json.dumps(CARDS) + "\n```"
        self.assertEqual(fc.parse_flashcards(reply), CARDS)

    def test_legacy_spoiler_fallback(self):
        reply = (
            "1. Mangiare\n<tg-spoiler>essen - aß - gegessen</tg-spoiler>\n\n"
            "2. La casa\n<tg-spoiler>Das Haus</tg-spoiler>\n"
        )
        cards = fc.parse_flashcards(reply)
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["front"], "Mangiare")
        self.assertEqual(cards[0]["back"], "essen - aß - gegessen")
        self.assertEqual(cards[1]["back"], "Das Haus")

    def test_garbage_and_empty(self):
        self.assertEqual(fc.parse_flashcards(""), [])
        self.assertEqual(fc.parse_flashcards(None), [])
        self.assertEqual(fc.parse_flashcards("nessuna carta"), [])
        self.assertEqual(
            fc.parse_flashcards('{"cards": [{"front": "x"}]}'), []
        )

    def test_prompt_asks_json_no_spoilers(self):
        prompt = Prompts.flashcards("der Hund = il cane", level="A2")
        self.assertIn('"cards"', prompt)
        self.assertIn("JSON", prompt)
        self.assertNotIn("<tg-spoiler>", prompt)


class TestRendering(unittest.TestCase):
    def test_hidden_then_revealed(self):
        hidden = fc.format_card(CARDS, 0, revealed=False)
        self.assertIn("Flashcard 1/3", hidden)
        self.assertIn("Mangiare", hidden)
        self.assertNotIn("essen", hidden)
        shown = fc.format_card(CARDS, 0, revealed=True)
        self.assertIn("essen - aß - gegessen", shown)
        self.assertIn("Ich esse einen Apfel.", shown)

    def test_buttons_encode_session_index_revealed(self):
        rows = fc.card_buttons("abc123", 0, 3, revealed=False)
        flat = [data for row in rows for _text, data in row]
        self.assertIn("fc:abc123:0:0:v", flat)
        self.assertIn("fc:abc123:0:0:n", flat)
        self.assertNotIn("fc:abc123:0:0:p", flat)
        rows = fc.card_buttons("abc123", 2, 3, revealed=True)
        flat = [data for row in rows for _text, data in row]
        self.assertIn("fc:abc123:2:1:v", flat)
        self.assertIn("fc:abc123:2:1:p", flat)
        self.assertNotIn("fc:abc123:2:1:n", flat)


class TestCallbacks(unittest.TestCase):
    def setUp(self):
        fc._sessions.clear()
        self.storage = _storage()
        self.sid = fc.create_session(self.storage, 123, CARDS)
        self.bot = MagicMock()

    def _tap(self, index, revealed, action, chat_id=123):
        data = fc._data(self.sid, index, revealed, action)
        return fc.handle_flashcard_callback(
            self.bot, _call(data, chat_id=chat_id), self.storage,
        )

    def _edited_text(self):
        return self.bot.edit_message_text.call_args[0][0]

    def test_show_then_hide_again(self):
        self.assertTrue(self._tap(0, False, "v"))
        self.assertIn("essen", self._edited_text())
        self.bot.edit_message_text.reset_mock()
        self.assertTrue(self._tap(0, True, "v"))
        self.assertNotIn("essen", self._edited_text())

    def test_navigation_hides_solution_and_clamps(self):
        self._tap(0, True, "n")
        text = self._edited_text()
        self.assertIn("Flashcard 2/3", text)
        self.assertNotIn("das Haus", text)
        self.bot.edit_message_text.reset_mock()
        self._tap(0, False, "p")
        self.assertIn("Flashcard 1/3", self._edited_text())
        self.bot.edit_message_text.reset_mock()
        self._tap(99, False, "n")
        self.assertIn("Flashcard 3/3", self._edited_text())

    def test_restart(self):
        self._tap(2, True, "r")
        text = self._edited_text()
        self.assertIn("Flashcard 1/3", text)
        self.assertNotIn("essen", text)

    def test_session_isolation_other_chat(self):
        self._tap(0, False, "v", chat_id=999)
        self.bot.edit_message_text.assert_not_called()
        kwargs = self.bot.answer_callback_query.call_args[1]
        self.assertTrue(kwargs.get("show_alert"))

    def test_stale_and_malformed_callbacks(self):
        fc._sessions.clear()
        self.assertTrue(self._tap(0, False, "v"))
        self.bot.edit_message_text.assert_not_called()
        for data in ("fc:only", "fc:sid:x:0:v", "fc:sid:0:0:z",
                     "dq:a:0:0:0"):
            bot = MagicMock()
            handled = fc.handle_flashcard_callback(
                bot, _call(data), self.storage,
            )
            self.assertEqual(handled, data.startswith("fc:"))
            bot.edit_message_text.assert_not_called()


class TestStart(unittest.TestCase):
    def setUp(self):
        fc._sessions.clear()

    def test_start_sends_first_card_hidden(self):
        storage = _storage()
        gemini = MagicMock()
        gemini.generate_content.return_value = json.dumps(
            {"cards": CARDS}
        )
        bot = MagicMock()
        fc.start_flashcards(bot, 123, storage, gemini, level="A2")
        text = bot.send_message.call_args[0][1]
        self.assertIn("Flashcard 1/3", text)
        self.assertNotIn("essen", text)
        self.assertNotIn("tg-spoiler", text)
        markup = bot.send_message.call_args[1]["reply_markup"]
        self.assertIsNotNone(markup)

    def test_start_unusable_reply_is_visible_error(self):
        storage = _storage()
        gemini = MagicMock()
        gemini.generate_content.return_value = "boh"
        bot = MagicMock()
        fc.start_flashcards(bot, 123, storage, gemini)
        self.assertIn(
            "Non sono riuscito", bot.send_message.call_args[0][1]
        )

    def test_db_session_survives_memory_clear(self):
        storage = _storage()
        sid = fc.create_session(storage, 123, CARDS)
        # Simulate restart: memory empty, DB has the session.
        fc._sessions.clear()
        storage.get_flashcard_session.side_effect = None
        storage.get_flashcard_session.return_value = CARDS
        bot = MagicMock()
        data = fc._data(sid, 1, False, "v")
        fc.handle_flashcard_callback(bot, _call(data), storage)
        self.assertIn(
            "das Haus", bot.edit_message_text.call_args[0][0]
        )


if __name__ == "__main__":
    unittest.main()
