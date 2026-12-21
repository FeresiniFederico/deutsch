"""Rich /context browser: parse, render, pagination, search."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from tests.stubs import install_stubs

install_stubs()

from handlers import context_browser  # noqa: E402
from handlers.context_browser import (  # noqa: E402
    PAGE_SIZE,
    handle_context_callback,
    handle_context_search_text,
    parse_context_lines,
    render_context,
    render_context_rich_html,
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


def rich_html_arg(rich_message):
    """HTML from a real InputRichMessage or the stubbed class."""
    html = getattr(rich_message, "html", None)
    if isinstance(html, str):
        return html
    return context_browser.InputRichMessage.call_args.kwargs["html"]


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


    def test_rich_html_native_table(self):
        rich = render_context_rich_html(self.data, "level", 0)
        self.assertIn("<h2>📚 Il tuo contesto · A2</h2>", rich)
        self.assertIn("<table bordered striped>", rich)
        self.assertIn(
            "<tr><th>Tedesco</th><th>Italiano</th></tr>", rich)
        self.assertIn(
            "<tr><td><b>Wort0</b></td><td>parola0</td></tr>",
            rich)
        self.assertNotIn("Wort15", rich)

    def test_rich_html_escapes_and_raw_below_table(self):
        data = dict(self.data)
        data["level_entries"] = [
            {"german": "<b>x</b>", "italian": "a & b"}]
        data["level_raw"] = ["<raw & line>"]
        rich = render_context_rich_html(data, "level", 0)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", rich)
        self.assertIn("a &amp; b", rich)
        self.assertIn("<li><i>&lt;raw &amp; line&gt;</i></li>", rich)
        self.assertLess(rich.index("</table>"),
                        rich.index("Righe non riconosciute"))

    def test_rich_html_empty_state_has_no_table(self):
        data = dict(self.data)
        data["personal_entries"] = []
        data["personal_raw"] = []
        rich = render_context_rich_html(data, "personal", 0)
        self.assertNotIn("<table", rich)
        self.assertIn("Non hai ancora parole personali.", rich)
        self.assertIn("Aggiungile con /parola.", rich)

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
        self.bot.send_message.assert_not_called()
        args = self.bot.send_rich_message.call_args.args
        kwargs = self.bot.send_rich_message.call_args.kwargs
        self.assertEqual(7, args[0])
        self.assertIn("<table bordered striped>",
                      rich_html_arg(args[1]))
        self.assertIsNotNone(kwargs["reply_markup"])

    def test_send_context_rich_rejected_falls_back(self):
        rejected = Exception("Bad Request: rich message unsupported")
        rejected.error_code = 400
        self.bot.send_rich_message.side_effect = rejected
        send_context(self.bot, self.storage, 7)
        kwargs = self.bot.send_message.call_args.kwargs
        self.assertEqual("HTML", kwargs["parse_mode"])
        self.assertIn("Wort0", self.bot.send_message.call_args.args[1])
        self.assertIsNotNone(kwargs["reply_markup"])

    def test_send_context_missing_rich_method_falls_back(self):
        del self.bot.send_rich_message
        send_context(self.bot, self.storage, 7)
        self.assertIn("Wort0", self.bot.send_message.call_args.args[1])

    def test_send_context_unknown_rich_failure_no_duplicate(self):
        self.bot.send_rich_message.side_effect = RuntimeError("timeout")
        send_context(self.bot, self.storage, 7)
        # send_context reports the failure visibly; it must not
        # also send a plain duplicate of a possibly delivered page.
        self.assertEqual(1, self.bot.send_message.call_count)
        self.assertIn("Errore nel recupero",
                      self.bot.send_message.call_args.args[1])

    def test_modifica_button_opens_edit_search(self):
        handle_context_callback(
            self.bot, make_call("ctx:modifica"), self.storage)
        self.assertEqual("edit_search", self.storage.wizard["step"])
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("Quale parola vuoi modificare?", text)

    def test_pagination_callback_edits(self):
        handle_context_callback(self.bot, make_call("ctx:level:1"), self.storage)
        self.bot.edit_message_text.assert_called_once()
        kwargs = self.bot.edit_message_text.call_args.kwargs
        self.assertNotIn("text", kwargs)
        self.assertEqual(7, kwargs["chat_id"])
        self.assertEqual(99, kwargs["message_id"])
        self.assertIn(f"Wort{PAGE_SIZE}",
                      rich_html_arg(kwargs["rich_message"]))
        self.assertIsNotNone(kwargs["reply_markup"])

    def test_pagination_rich_edit_rejected_plain_edit(self):
        rejected = Exception("Bad Request: rich message unsupported")
        rejected.error_code = 400
        self.bot.edit_message_text.side_effect = [rejected, None]
        handle_context_callback(self.bot, make_call("ctx:level:1"), self.storage)
        self.assertEqual(2, self.bot.edit_message_text.call_count)
        plain = self.bot.edit_message_text.call_args_list[1]
        self.assertIn(f"Wort{PAGE_SIZE}", plain.args[0])
        self.assertEqual("HTML", plain.kwargs["parse_mode"])
        self.bot.send_message.assert_not_called()

    def test_pagination_rich_not_modified_no_plain_copy(self):
        self.bot.edit_message_text.side_effect = Exception(
            "Bad Request: message is not modified")
        handle_context_callback(self.bot, make_call("ctx:level:1"), self.storage)
        self.assertEqual(1, self.bot.edit_message_text.call_count)
        self.bot.send_message.assert_not_called()

    def test_search_flow_db_state(self):
        handle_context_callback(
            self.bot, make_call("ctx:search:level"), self.storage)
        self.assertEqual("context_search", self.storage.wizard["step"])
        consumed = handle_context_search_text(
            self.bot, self.storage, 7, "apfel")
        self.assertTrue(consumed)
        self.assertEqual("context_results", self.storage.wizard["step"])
        rich = rich_html_arg(
            self.bot.send_rich_message.call_args.args[1])
        self.assertIn("der Apfel", rich)
        self.assertIn("Risultati per «apfel»: 1", rich)
        self.assertIn("<table bordered striped>", rich)
        # Clear search returns to full list, state gone.
        handle_context_callback(
            self.bot, make_call("ctx:clear:level"), self.storage)
        self.assertIsNone(self.storage.wizard)

    def test_search_no_match_and_annulla(self):
        self.storage.set_personal_word_wizard(
            7, "context_search", {"tab": "personal"})
        self.assertTrue(handle_context_search_text(
            self.bot, self.storage, 7, "zzz"))
        rich = rich_html_arg(
            self.bot.send_rich_message.call_args.args[1])
        self.assertIn("Risultati per «zzz»: 0", rich)
        self.assertNotIn("<table", rich)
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
