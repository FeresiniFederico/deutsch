"""
Tests for button-driven flashcards (handlers/flashcards.py):
deterministic word-list parsing and sampling (no AI),
show/hide one solution at a time, navigation, session
isolation, stale callbacks, and the DB session store.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import random
import unittest
from unittest.mock import MagicMock

from handlers import flashcards as fc

CARDS = [
    {"front": "Mangiare", "back": "essen - aß - gegessen",
     "example": "Ich esse einen Apfel."},
    {"front": "La casa", "back": "das Haus", "example": ""},
    {"front": "Andare", "back": "gehen - ging - gegangen",
     "example": ""},
]

CONTEXT = """- der Hund — il cane
- die Katze — il gatto
- das Haus — la casa
- essen - aß - gegessen = mangiare
- gehen = andare
- beschweren (sich) — lamentarsi

Parole personali:
der Hund = il cane (personale)
kaputt = rotto
riga malformata senza separatore
= senza tedesco
ohne Übersetzung =
"""

def _call(data, chat_id=123, message_id=7):
    call = MagicMock()
    call.id = "cb1"
    call.data = data
    call.message.chat.id = chat_id
    call.message.message_id = message_id
    return call


def _storage(cards_by_session=None):
    storage = MagicMock()
    storage.get_context.return_value = CONTEXT
    storage.save_flashcard_session.return_value = None
    store = cards_by_session or {}
    storage.get_flashcard_session.side_effect = (
        lambda chat_id, sid: store.get((chat_id, sid))
    )
    return storage


class TestParsing(unittest.TestCase):
    def test_parses_equals_and_dash_lines(self):
        cards = fc.parse_word_list(CONTEXT)
        by_back = {c["back"]: c["front"] for c in cards}
        self.assertEqual(by_back["die Katze"], "il gatto")
        self.assertEqual(by_back["essen - aß - gegessen"], "mangiare")
        self.assertEqual(by_back["beschweren (sich)"], "lamentarsi")
        self.assertEqual(by_back["kaputt"], "rotto")

    def test_personal_entry_overrides_common_duplicate(self):
        cards = fc.parse_word_list(CONTEXT)
        hund = [c for c in cards if c["back"] == "der Hund"]
        self.assertEqual(len(hund), 1)
        self.assertEqual(hund[0]["front"], "il cane (personale)")

    def test_malformed_lines_ignored(self):
        self.assertEqual(fc.parse_word_list(""), [])
        self.assertEqual(fc.parse_word_list(None), [])
        self.assertEqual(fc.parse_word_list("nessuna carta\nParole personali:"), [])
        cards = fc.parse_word_list(CONTEXT)
        fronts = [c["front"] for c in cards]
        self.assertNotIn("senza tedesco", fronts)
        self.assertTrue(all(c["example"] == "" for c in cards))

    def test_sample_without_replacement(self):
        cards = fc.parse_word_list(CONTEXT)
        sample = fc.sample_cards(cards, count=5, rng=random.Random(42))
        self.assertEqual(len(sample), 5)
        self.assertEqual(len({c["back"] for c in sample}), 5)
        # Same seed, same sample: deterministic given the rng.
        again = fc.sample_cards(cards, count=5, rng=random.Random(42))
        self.assertEqual(sample, again)
        # Count larger than the pool returns the whole pool.
        self.assertEqual(
            len(fc.sample_cards(cards, count=99, rng=random.Random(1))),
            len(cards),
        )


class TestRendering(unittest.TestCase):
    def test_solution_inside_spoiler(self):
        # Federico, 2026-12-24: solution in the message
        # behind a spoiler, tap reveals client-side, no
        # Mostra soluzione button / backend call.
        text = fc.format_card(CARDS, 0, revealed=False)
        self.assertIn("Flashcard 1/3", text)
        self.assertIn("Mangiare", text)
        self.assertIn("<tg-spoiler>", text)
        self.assertIn("essen - aß - gegessen", text)
        self.assertIn("Ich esse einen Apfel.", text)
        self.assertLess(text.index("Mangiare"),
                        text.index("<tg-spoiler>"))

    def test_buttons_encode_session_index_revealed(self):
        rows = fc.card_buttons("abc123", 0, 3, revealed=False)
        flat = [data for row in rows for _text, data in row]
        self.assertNotIn("fc:abc123:0:0:v", flat)
        self.assertIn("fc:abc123:0:0:n", flat)
        self.assertNotIn("fc:abc123:0:0:p", flat)
        rows = fc.card_buttons("abc123", 2, 3, revealed=True)
        flat = [data for row in rows for _text, data in row]
        self.assertNotIn("fc:abc123:2:1:v", flat)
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
        # Navigation sends a FRESH card message (editing
        # would keep the spoiler revealed) and deletes the
        # old one; the newest sent text is the current card.
        return self.bot.send_message.call_args[0][1]

    def test_legacy_show_button_still_renders_spoiler(self):
        # Old messages may still carry the v button; tapping
        # it re-renders the card with the spoiler solution.
        self.assertTrue(self._tap(0, False, "v"))
        self.assertIn("<tg-spoiler>", self._edited_text())
        self.assertIn("essen", self._edited_text())

    def test_navigation_hides_solution_and_clamps(self):
        self._tap(0, True, "n")
        text = self._edited_text()
        self.assertIn("Flashcard 2/3", text)
        # Solution present but spoiler-hidden on the new card.
        self.assertIn("<tg-spoiler>", text)
        self.assertLess(text.index("La casa"),
                        text.index("<tg-spoiler>"))
        # Old card message deleted, fresh one sent.
        self.bot.delete_message.assert_called()
        self.bot.send_message.reset_mock()
        self._tap(0, False, "p")
        self.assertIn("Flashcard 1/3", self._edited_text())
        self.bot.send_message.reset_mock()
        self._tap(99, False, "n")
        self.assertIn("Flashcard 3/3", self._edited_text())

    def test_restart(self):
        self._tap(2, True, "r")
        text = self._edited_text()
        self.assertIn("Flashcard 1/3", text)
        self.assertIn("<tg-spoiler>", text)

    def test_session_isolation_other_chat(self):
        self._tap(0, False, "v", chat_id=999)
        self.bot.send_message.assert_not_called()
        kwargs = self.bot.answer_callback_query.call_args[1]
        self.assertTrue(kwargs.get("show_alert"))

    def test_stale_and_malformed_callbacks(self):
        fc._sessions.clear()
        self.assertTrue(self._tap(0, False, "v"))
        self.bot.send_message.assert_not_called()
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

    def test_start_sends_first_card_hidden_no_ai(self):
        storage = _storage()
        bot = MagicMock()
        fc.start_flashcards(bot, 123, storage)
        text = bot.send_message.call_args[0][1]
        self.assertIn("Flashcard 1/", text)
        self.assertIn("tg-spoiler", text)
        markup = bot.send_message.call_args[1]["reply_markup"]
        self.assertIsNotNone(markup)

    def test_start_too_few_words_is_visible_error(self):
        storage = _storage()
        storage.get_context.return_value = "der Hund = il cane"
        bot = MagicMock()
        fc.start_flashcards(bot, 123, storage)
        self.assertIn(
            "Non ci sono abbastanza parole",
            bot.send_message.call_args[0][1],
        )

    def test_new_set_callback_regenerates(self):
        storage = _storage()
        sid = fc.create_session(storage, 123, CARDS)
        bot = MagicMock()
        data = fc._data(sid, 0, False, "w")
        self.assertTrue(
            fc.handle_flashcard_callback(bot, _call(data), storage)
        )
        # A fresh card message was sent for the new set.
        bot.send_message.assert_called()
        self.assertIn(
            "Flashcard 1/", bot.send_message.call_args[0][1]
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
            "das Haus", bot.send_message.call_args[0][1]
        )


if __name__ == "__main__":
    unittest.main()
