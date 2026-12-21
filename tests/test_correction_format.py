"""Traduzione correction rich-table rendering and fallback."""
import json
import unittest
from unittest.mock import MagicMock, patch

from tests.stubs import install_stubs

install_stubs()

from prompts.templates import Prompts  # noqa: E402
from services import correction_format  # noqa: E402
from services.correction_format import (  # noqa: E402
    parse_correction_payload,
    render_correction_rich_html,
    render_correction_text,
    send_correction,
)


PAYLOAD = {
    "items": [
        {
            "italian": "Ieri sono andato al mercato.",
            "student_answer": "Gestern ich bin zum Markt gegangen.",
            "correction": "Gestern bin ich zum Markt gegangen.",
            "explanation": (
                "Nel Perfekt il verbo coniugato <i>bin</i> resta "
                "in seconda posizione."
            ),
        },
        {
            "italian": "Ho comprato il pane fresco.",
            "student_answer": "Ich habe das frische Brot gekauft.",
            "correction": "Ich habe das frische Brot gekauft.",
            "explanation": "Questa frase è corretta.",
        },
    ],
    "summary": "Ottimo lavoro sul Perfekt.",
    "warning": 1,
}


class ParseCorrectionPayloadTest(unittest.TestCase):
    def test_valid_items_and_summary(self):
        payload = parse_correction_payload(PAYLOAD)
        self.assertEqual(2, len(payload["items"]))
        self.assertEqual(
            "Gestern ich bin zum Markt gegangen.",
            payload["items"][0]["student_answer"],
        )
        self.assertEqual(
            "Ottimo lavoro sul Perfekt.", payload["summary"])

    def test_all_correct_summary_only(self):
        payload = parse_correction_payload({
            "items": [],
            "summary": "✅ Tutte le frasi sono corrette.",
            "warning": 1,
        })
        self.assertEqual([], payload["items"])
        self.assertIn("Tutte le frasi", payload["summary"])

    def test_partial_item_rejected(self):
        self.assertIsNone(parse_correction_payload({
            "items": [{
                "italian": "Ciao.",
                "student_answer": "Hallo.",
                "correction": "Hallo.",
            }],
            "summary": "",
            "warning": 1,
        }))

    def test_empty_items_without_summary_rejected(self):
        self.assertIsNone(parse_correction_payload({
            "items": [], "summary": "", "warning": 1,
        }))

    def test_model_markup_is_sanitised(self):
        payload = parse_correction_payload({
            "items": [{
                "italian": "<table><tr><td>Pane & vino</td></tr></table>",
                "student_answer": "<script>alert(1)</script> Brot",
                "correction": "<strong>Brot</strong>",
                "explanation": "Usa <em>das Brot</em>.",
            }],
            "summary": "",
            "warning": 1,
        })
        item = payload["items"][0]
        self.assertEqual("Pane &amp; vino", item["italian"])
        self.assertEqual("alert(1) Brot", item["student_answer"])
        self.assertEqual("<b>Brot</b>", item["correction"])
        self.assertEqual("Usa <i>das Brot</i>.", item["explanation"])


class RenderCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.payload = parse_correction_payload(PAYLOAD)

    def test_rich_quote_table_then_explanation(self):
        rich = render_correction_rich_html(self.payload)
        self.assertIn(
            "<blockquote><b>Italiano:</b> "
            "Ieri sono andato al mercato.</blockquote>",
            rich,
        )
        self.assertIn("<table bordered striped>", rich)
        self.assertIn(
            "<tr><th>Tua risposta</th><th>Correzione</th></tr>",
            rich,
        )
        self.assertIn(
            "<td>Gestern ich bin zum Markt gegangen.</td>"
            "<td>Gestern bin ich zum Markt gegangen.</td>",
            rich,
        )
        self.assertLess(rich.index("</table>"),
                        rich.index("<b><u>Spiegazione:</u></b>"))
        self.assertIn("<p>Ottimo lavoro sul Perfekt.</p>", rich)

    def test_text_fallback_keeps_previous_stacked_layout(self):
        text = render_correction_text(self.payload)
        self.assertIn("<blockquote>\n<b>Italiano:</b>", text)
        self.assertIn(
            "<b><u>Tua risposta:</u></b> "
            "Gestern ich bin zum Markt gegangen.",
            text,
        )
        self.assertIn(
            "<b><u>Correzione:</u></b> "
            "Gestern bin ich zum Markt gegangen.",
            text,
        )
        self.assertIn("<b><u>Spiegazione:</u></b>", text)
        self.assertNotIn("<table", text)


class SendCorrectionTest(unittest.TestCase):
    def setUp(self):
        self.payload = parse_correction_payload(PAYLOAD)
        self.bot = MagicMock()
        self.sent_text = []

    def _rich_html_arg(self):
        rich_message = self.bot.send_rich_message.call_args.args[1]
        html = getattr(rich_message, "html", None)
        if isinstance(html, str):
            return html
        return correction_format.InputRichMessage.call_args.kwargs["html"]

    def test_sends_rich_message(self):
        send_correction(
            self.bot, 7, self.payload, self.sent_text.append)
        self.bot.send_rich_message.assert_called_once()
        self.assertIn("<table bordered striped>",
                      self._rich_html_arg())
        self.assertEqual([], self.sent_text)

    def test_definite_rejection_falls_back_to_text(self):
        rejected = Exception("Bad Request: rich message rejected")
        rejected.error_code = 400
        self.bot.send_rich_message.side_effect = rejected
        send_correction(
            self.bot, 7, self.payload, self.sent_text.append)
        self.assertEqual(1, len(self.sent_text))
        self.assertIn("<b><u>Tua risposta:</u></b>",
                      self.sent_text[0])

    def test_unknown_failure_does_not_duplicate_as_text(self):
        self.bot.send_rich_message.side_effect = RuntimeError("timeout")
        with self.assertRaises(RuntimeError):
            send_correction(
                self.bot, 7, self.payload, self.sent_text.append)
        self.assertEqual([], self.sent_text)


class CorrectionPromptTest(unittest.TestCase):
    def test_prompt_requests_structured_items_not_table_html(self):
        prompt = Prompts.exercise_correction("esercizio", "risposta")
        self.assertIn('"items"', prompt)
        self.assertIn('"student_answer"', prompt)
        self.assertIn('"explanation"', prompt)
        self.assertIn('"summary"', prompt)
        self.assertIn("affiancate in una tabella", prompt)
        self.assertNotIn('"correction": "La correzione completa', prompt)


class CorrectionHandlerTest(unittest.TestCase):
    def test_structured_correction_uses_rich_table(self):
        from handlers.telegram import handle_student_solution

        bot = MagicMock()
        storage = MagicMock()
        storage.get_exercise.return_value = "ESERCIZIO"
        storage.get_user_level.return_value = "A2"
        gemini = MagicMock()
        gemini.generate_content.return_value = json.dumps(PAYLOAD)
        with patch("handlers.telegram.get_streak",
                   return_value=(1, 1)), \
             patch("handlers.telegram.save_last_run_date"), \
             patch("handlers.telegram.update_progress_card"), \
             patch("handlers.telegram.send_correction") as send:
            handle_student_solution(
                bot, 7, "mia soluzione", storage, gemini)
        send.assert_called_once()
        payload = send.call_args.args[2]
        self.assertEqual(2, len(payload["items"]))
        storage.clear_current_exercise.assert_called_once_with(7)

    def test_legacy_correction_shape_still_sent(self):
        from handlers.telegram import handle_student_solution

        bot = MagicMock()
        storage = MagicMock()
        storage.get_exercise.return_value = "ESERCIZIO"
        storage.get_user_level.return_value = "A2"
        gemini = MagicMock()
        gemini.generate_content.return_value = json.dumps({
            "correction": "<b>Correzione:</b> Der Hund schläft.",
            "warning": 1,
        })
        with patch("handlers.telegram.get_streak",
                   return_value=(1, 1)), \
             patch("handlers.telegram.save_last_run_date"), \
             patch("handlers.telegram.update_progress_card"), \
             patch("handlers.telegram.send_long_message") as send_long:
            handle_student_solution(
                bot, 7, "mia soluzione", storage, gemini)
        self.assertIn(
            "Der Hund schläft",
            send_long.call_args.kwargs["text"],
        )


if __name__ == "__main__":
    unittest.main()
