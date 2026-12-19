"""Rich /context browser: parse, render, pagination, search."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from tests.stubs import install_stubs

install_stubs()

from handlers.context_browser import (  # noqa: E402
    PAGE_SIZE,
    handle_context_callback,
    handle_context_search_text,
    parse_context_lines,
    render_context,
    search_entries,
    send_context,
)

LEVEL = "\n".join(
    [f"Wort{i} = parola{i}" for i in range(40)]
    + ["der Apfel = la mela", "riga senza separatore", "Titolo:"]
)
PERSONAL = "der Hund = il cane\nessen - aß - gegessen = mangiare"


class FakeStorage:
    def __init__(self):
        self.wizard = None

    def get_user_level(self, chat_id=None):
        return "A2"

    def get_personal_context(self, chat_id):
        return PERSONAL

    def get_context(self, chat_id=None):
        return LEVEL + "\n\nParole personali:\n" + PERSONAL

    def get_personal_word_wizard(self, chat_id):
        return self.wizard

    def set_personal_word_wizard(self, chat_id, step, data):
        self.wizard = {"step": step, "data": data, "expired": False}

    def clear_personal_word_wizard(self, chat_id):
        existed = self.wizard is not None
        self.wizard = None
        return existed


def make_call(data):
    return SimpleNamespace(
        id="cb1", data=data,
        message=SimpleNamespace(
            chat=SimpleNamespace(id=7), message_id=99),
        from_user=SimpleNamespace(id=7),
    )


def buttons(data, tab, page, pages, query=None):
    from handlers.context_browser import context_buttons
    return [b for row in context_buttons(data, tab, page, pages, query)
            for b in row]


class ParseTest(unittest.TestCase):
    def test_entries_and_raw(self):
        entries, raw = parse_context_lines(LEVEL)
        self.assertEqual(41, len(entries))
        self.assertEqual(
            ["riga senza separatore", "Titolo:"], raw)

    def test_duplicates_kept_and_bullets(self):
        entries, raw = parse_context_lines(
            "- der Hund — il cane\nder Hund = il cane\n\n")
        self.assertEqual(2, len(entries))
        self.assertEqual([], raw)

    def test_search_regex_escaped_case_insensitive(self):
        entries, raw = parse_context_lines(LEVEL)
        matched, _ = search_entries(entries, raw, "APFEL")
        self.assertEqual(["der Apfel"], [e["german"] for e in matched])
        matched, _ = search_entries(entries, raw, "mela")
        self.assertEqual(1, len(matched))
        # Literal, not a user regex: "Wort.*" matches nothing.
        matched, _ = search_entries(entries, raw, "Wort.*")
        self.assertEqual([], matched)
        _, matched_raw = search_entries(entries, raw, "separatore")
        self.assertEqual(["riga senza separatore"], matched_raw)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.storage = FakeStorage()
        from handlers.context_browser import _lists
        self.data = _lists(self.storage, 7)

    def test_header_counts_tabs_table(self):
        text, markup = render_context(self.data, "level", 0)
        self.assertIn("Il tuo contesto · A2", text)
        self.assertIn("41 parole livello · 2 personali", text)
        self.assertNotIn("blockquote", text)
        self.assertNotIn("<pre>", text)
        self.assertIn("<b>Tedesco — Italiano</b>", text)
        self.assertIn("<b>Wort0</b> — parola0", text)
        self.assertIn("Wort0", text)
        self.assertIn("parola0", text)
        labels = [t for t, _ in buttons(self.data, "level", 0, 3)]
        self.assertIn("✅ Livello A2", labels)
        self.assertIn("Personali", labels)
        self.assertIn("🔍 Cerca una parola", labels)
        self.assertIn("✏️ Modifica", labels)

    def test_pagination_pages_and_raw_last(self):
        pages = -(-43 // PAGE_SIZE)
        text, markup = render_context(self.data, "level", pages - 1)
        self.assertIn(f"Pagina {pages}/{pages}", str(buttons(self.data, "level", pages-1, pages)))
        self.assertIn("Righe non riconosciute", text)
        self.assertIn("riga senza separatore", text)
        # Page clamped.
        text2, _ = render_context(self.data, "level", 999)
        self.assertEqual(text, text2)

    def test_personal_tab(self):
        text, markup = render_context(self.data, "personal", 0)
        self.assertIn("der Hund", text)
        self.assertIn("il cane", text)
        self.assertIn("✅ Personali", [t for t, _ in buttons(self.data, "personal", 0, 1)])

    def test_html_escaped(self):
        data = dict(self.data)
        data["level_entries"] = [
            {"german": "<b>x</b>", "italian": "a & b"}]
        data["level_raw"] = []
        text, _ = render_context(data, "level", 0)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", text)
        self.assertIn("a &amp; b", text)


    def test_rows_normal_size_no_truncation(self):
        data = dict(self.data)
        data["level_entries"] = [
            {"german": "der Apfel", "italian": "la mela"},
            {"german": "essen - aß - gegessen und getrunken",
             "italian": "mangiare molto lentamente insieme"},
        ]
        data["level_raw"] = []
        text, _ = render_context(data, "level", 0)
        self.assertNotIn("<pre>", text)
        self.assertIn("<b>der Apfel</b> — la mela", text)
        # Long entries shown in full, wrapping naturally.
        self.assertIn("essen - aß - gegessen und getrunken", text)
        self.assertIn("mangiare molto lentamente insieme", text)
        self.assertNotIn("…", text)

class FlowTest(unittest.TestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.storage = FakeStorage()

    def test_send_context(self):
        send_context(self.bot, self.storage, 7)
        kwargs = self.bot.send_message.call_args.kwargs
        self.assertEqual("HTML", kwargs["parse_mode"])
        self.assertIsNotNone(kwargs["reply_markup"])

    def test_modifica_button_opens_edit_search(self):
        handle_context_callback(
            self.bot, make_call("ctx:modifica"), self.storage)
        self.assertEqual("edit_search", self.storage.wizard["step"])
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("Quale parola vuoi modificare?", text)

    def test_pagination_callback_edits(self):
        handle_context_callback(self.bot, make_call("ctx:level:1"), self.storage)
        self.bot.edit_message_text.assert_called_once()
        text = self.bot.edit_message_text.call_args.args[0]
        self.assertIn(f"Wort{PAGE_SIZE}", text)

    def test_search_flow_db_state(self):
        handle_context_callback(
            self.bot, make_call("ctx:search:level"), self.storage)
        self.assertEqual("context_search", self.storage.wizard["step"])
        consumed = handle_context_search_text(
            self.bot, self.storage, 7, "apfel")
        self.assertTrue(consumed)
        self.assertEqual("context_results", self.storage.wizard["step"])
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("der Apfel", text)
        self.assertIn("Risultati per «apfel»: 1", text)
        # Clear search returns to full list, state gone.
        handle_context_callback(
            self.bot, make_call("ctx:clear:level"), self.storage)
        self.assertIsNone(self.storage.wizard)

    def test_search_no_match_and_annulla(self):
        self.storage.set_personal_word_wizard(
            7, "context_search", {"tab": "personal"})
        self.assertTrue(handle_context_search_text(
            self.bot, self.storage, 7, "zzz"))
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("Risultati per «zzz»: 0", text)
        self.assertTrue(handle_context_search_text(
            self.bot, self.storage, 7, "annulla"))
        self.assertIsNone(self.storage.wizard)

    def test_no_search_state_falls_through(self):
        self.assertFalse(handle_context_search_text(
            self.bot, self.storage, 7, "ciao"))
        self.storage.set_personal_word_wizard(7, "add_word", {})
        self.assertFalse(handle_context_search_text(
            self.bot, self.storage, 7, "der Hund"))


if __name__ == "__main__":
    unittest.main()
