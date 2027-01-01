"""
Tests: teacher/certificate prompt framing by DB level, and the
morning word of the day (parse, choose, send order, failures).
"""
import os
import random
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts import Prompts
from services.word_of_day import (
    generate_word_message,
    send_manual_word,
    send_word_of_day,
)

CONTEXT = (
    "Parole A2:\n"
    "der Bahnhof = la stazione\n"
    "hinzufügen (fügt hinzu) = aggiungere (Verbo separabile)\n"
    "- die Krankenkasse — la cassa malati\n"
    "\n"
    "Parole personali:\n"
    "treu = fedele\n"
    "der Bahnhof = la stazione\n"  # duplicate, deduped
    "riga senza separatore\n"
)


class TestTeacherSentence(unittest.TestCase):
    def test_level_interpolated_and_normalised(self):
        for level in ("A1", "a2", " B1 ", "C2"):
            sentence = Prompts.teacher_sentence(level)
            self.assertIn(
                f"esame di certificazione di livello "
                f"{level.strip().upper()}", sentence,
            )
            self.assertIn("insegnante di tedesco", sentence)

    def test_unknown_level_falls_back_to_a1(self):
        for level in (None, "", "XYZ", "A3", "principiante"):
            self.assertIn(
                "livello A1", Prompts.teacher_sentence(level),
            )

    def test_all_context_prompts_carry_teacher_framing(self):
        prompts = [
            Prompts.daily_exercise(["Titolo"], theme="il mercato", level="B1"),
            Prompts.text_msg("der Hund = il cane", level="B1"),
            Prompts.audio_translation("Il cane", level="B1"),
            Prompts.exercise_correction("Frase", "Antwort", level="B1"),
            Prompts.conversation_start("ctx", "hint", level="B1"),
            Prompts.conversation_reply("ctx", "[]", "Hallo", level="B1"),
            Prompts.word_of_day("der Hund", "il cane", level="B1"),
        ]
        for prompt in prompts:
            self.assertIn(
                "esame di certificazione di livello B1", prompt,
            )
            self.assertNotIn("livello A2", prompt)

    def test_daily_prompt_teacher_sentence_outside_context_markers(self):
        prompt = Prompts.daily_exercise(
            ["Il dativo"], theme="il mercato", level="A2",
        )
        between = prompt.split("<titoli_lezioni>")[1].split(
            "</titoli_lezioni>")[0]
        self.assertIn("Il dativo", between)
        self.assertNotIn("insegnante", between)


def make_storage(last=None):
    storage = MagicMock()
    storage.get_last_word_of_day.return_value = last
    return storage


def gemini_picking(picks, explanation="🌅 <b>Parola</b> testo"):
    """Gemini mock: JSON picks in order, then the explanation."""
    gemini = MagicMock()
    replies = [
        '{"german": "%s", "italian": "%s"}' % pick for pick in picks
    ] + [explanation]
    gemini.generate_content.side_effect = replies
    return gemini


class TestSendWordOfDay(unittest.TestCase):
    def test_sends_random_word_and_records(self):
        bot = MagicMock()
        gemini = gemini_picking([("der Schmetterling", "la farfalla")])
        storage = make_storage()
        ok = send_word_of_day(
            bot, 123, storage, gemini, "A2", "2026-12-15",
        )
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        self.assertEqual(
            bot.send_message.call_args.kwargs.get("parse_mode"),
            "HTML",
        )
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("esame di certificazione di livello A2", pick_prompt)
        # No exclusion list: any random word is fine.
        self.assertNotIn("der Bahnhof", pick_prompt)
        explain_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("der Schmetterling", explain_prompt)
        self.assertIn("Etimologia", explain_prompt)
        storage.set_last_word_of_day.assert_called_once_with(
            "der Schmetterling", "2026-12-15", 123,
        )

    def test_word_already_in_context_is_fine_no_retry(self):
        bot = MagicMock()
        # Pick is in the context: accepted as-is, one pick call.
        gemini = gemini_picking([("der Bahnhof", "la stazione")])
        storage = make_storage()
        ok = send_word_of_day(
            bot, 123, storage, gemini, "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        self.assertEqual(gemini.generate_content.call_count, 2)
        storage.set_last_word_of_day.assert_called_once_with(
            "der Bahnhof", "2026-12-15", 123,
        )

    def test_yesterdays_word_excluded(self):
        bot = MagicMock()
        gemini = gemini_picking([("die Wolke", "la nuvola")])
        storage = make_storage(last=("der Regenbogen", "2026-12-14"))
        ok = send_word_of_day(
            bot, 123, storage, gemini, "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("der Regenbogen", pick_prompt)

    def test_already_sent_today_skips(self):
        bot, gemini = MagicMock(), MagicMock()
        storage = make_storage(last=("treu", "2026-12-15"))
        ok = send_word_of_day(
            bot, 123, storage, gemini, "A1", "2026-12-15",
        )
        self.assertFalse(ok)
        gemini.generate_content.assert_not_called()
        bot.send_message.assert_not_called()

    def test_gemini_failure_skips_without_raising(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.side_effect = RuntimeError("quota")
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_empty_explanation_skips(self):
        bot = MagicMock()
        gemini = gemini_picking(
            [("die Wolke", "la nuvola")], explanation="  ",
        )
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_teaches_word_without_context(self):
        bot = MagicMock()
        gemini = gemini_picking([("die Wolke", "la nuvola")])
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        bot.send_message.assert_called_once()


class TestManualWord(unittest.TestCase):
    def _pool_storage(self, last=None):
        storage = make_storage(last=last)
        storage.supports_word_queue = True
        storage.take_next_queue_word.return_value = {
            "id": 3, "remaining": 97, "word": "der Bahnhof",
            "message": "🌅 <b>Parola del giorno: der Bahnhof</b>",
        }
        return storage

    def test_manual_word_serves_queue_no_gemini(self):
        bot = MagicMock()
        gemini = MagicMock()
        storage = self._pool_storage(last=("die Wolke", "2026-12-15"))
        ok = send_manual_word(bot, 123, storage, gemini, "B1")
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        gemini.generate_content.assert_not_called()
        storage.take_next_queue_word.assert_called_once_with()
        # Value recorded, morning date untouched.
        storage.set_last_word.assert_called_once_with(
            "der Bahnhof", 123)
        storage.set_last_word_of_day.assert_not_called()

    def test_manual_word_queue_empty_falls_back(self):
        bot = MagicMock()
        storage = make_storage(last=("die Wolke", "2026-12-14"))
        storage.supports_word_queue = True
        storage.take_next_queue_word.return_value = None
        storage.get_word_queue_status.return_value = {
            "counter": 0, "max_id": 0, "remaining": 0, "total": 0}
        storage.get_level_contexts.return_value = {}
        gemini = gemini_picking([("der Blitz", "il fulmine")])
        self.assertTrue(send_manual_word(
            bot, 123, storage, gemini, "A1"))
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("Scelta di una parola", pick_prompt)
        storage.set_last_word.assert_called_once_with(
            "der Blitz", 123)

    def test_manual_word_failure_returns_false(self):
        bot, gemini = MagicMock(), MagicMock()
        storage = make_storage()
        storage.supports_word_queue = True
        storage.take_next_queue_word.return_value = None
        storage.get_word_queue_status.return_value = {
            "counter": 0, "max_id": 0, "remaining": 0, "total": 0}
        storage.get_level_contexts.return_value = {}
        gemini.generate_content.side_effect = RuntimeError("quota")
        ok = send_manual_word(bot, 123, storage, gemini, "A1")
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_generate_raises_on_unusable_pick(self):
        gemini = MagicMock()
        gemini.generate_content.return_value = "nessun json"
        with self.assertRaises(ValueError):
            generate_word_message(gemini, "A1")


class TestWordCommandRouting(unittest.TestCase):
    def _dispatch(self, text, in_conversation=False):
        from handlers.telegram import register_handlers
        from services.access import DbAccessService

        handlers = []
        bot = MagicMock()
        bot.message_handler.side_effect = (
            lambda **kw: (lambda fn: handlers.append(fn) or fn)
        )
        storage = MagicMock()
        storage.get_conversation_status.return_value = (
            "CONVERSATION" if in_conversation else ""
        )
        storage.get_context.return_value = CONTEXT
        storage.get_user_level.return_value = "A1"
        storage.get_last_word_of_day.return_value = None
        storage.get_user_tier.return_value = "free"
        storage.supports_word_queue = True
        storage.take_next_queue_word.return_value = {
            "id": 1, "remaining": 99, "word": "der Bahnhof",
            "message": "🌅 <b>Parola del giorno: der Bahnhof</b>",
        }
        gemini = MagicMock()
        register_handlers(
            bot, storage, gemini, MagicMock(),
            access=DbAccessService(storage),
        )
        handler = handlers[0]
        message = MagicMock()
        message.text = text
        message.chat.id = 123
        message.message_id = 1
        message.from_user.username = "federico"
        message.from_user.first_name = "Federico"
        with patch("handlers.telegram.threading.Thread") as thread:
            def _start():
                kwargs = thread.call_args.kwargs
                if kwargs["target"].__name__ == "handle_word_command":
                    kwargs["target"](*kwargs["args"])
            thread.return_value.start.side_effect = _start
            handler(message)
        return bot, storage, gemini

    def test_word_command_sends_word(self):
        bot, storage, gemini = self._dispatch("word")
        texts = [c.args[1] for c in bot.send_message.call_args_list
                 if len(c.args) > 1]
        self.assertTrue(any("Parola del giorno" in t for t in texts))
        gemini.generate_content.assert_not_called()
        storage.set_last_word.assert_called_once_with(
            "der Bahnhof", 123)

    def test_slash_word_command(self):
        bot, storage, gemini = self._dispatch("/word")
        gemini.generate_content.assert_not_called()
        storage.set_last_word.assert_called_once_with(
            "der Bahnhof", 123)

    def test_word_in_conversation_is_reply_not_command(self):
        bot, storage, _gemini = self._dispatch(
            "word", in_conversation=True,
        )
        storage.set_last_word.assert_not_called()

    def test_word_failure_replies_retry_message(self):
        from handlers.telegram import handle_word_command

        bot, storage, gemini = MagicMock(), MagicMock(), MagicMock()
        storage.get_context.return_value = CONTEXT
        storage.get_user_level.return_value = "A1"
        storage.get_last_word_of_day.return_value = None
        storage.supports_word_queue = True
        storage.take_next_queue_word.return_value = None
        storage.get_word_queue_status.return_value = {
            "counter": 0, "max_id": 0, "remaining": 0, "total": 0}
        storage.get_level_contexts.return_value = {}
        gemini.generate_content.side_effect = RuntimeError("quota")
        handle_word_command(bot, 123, storage, gemini)
        texts = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("Riprova" in t for t in texts))

    def test_help_lists_word(self):
        from handlers.telegram import format_supported_inputs

        self.assertIn("word", format_supported_inputs())


class TestMorningTaskOrder(unittest.TestCase):
    """Word of the day goes out before the exercise, auto only."""

    def _run_task(self, is_auto):
        import bot as bot_module

        sent = []
        fake_bot = MagicMock()
        fake_bot.send_message.side_effect = (
            lambda chat_id, text, **kw: sent.append(text)
        )
        fake_bot.send_rich_message.side_effect = (
            lambda chat_id, rich_message, **kw:
            sent.append(rich_message.html)
        )
        storage = MagicMock()
        storage.get_context.return_value = CONTEXT
        storage.get_user_level.return_value = "B1"
        storage.get_last_word_of_day.return_value = None
        storage.get_next_exercise.return_value = None
        storage.get_pregenerated.return_value = None
        storage.get_user_status.return_value = ""
        gemini = MagicMock()
        gemini.generate_content.side_effect = (
            lambda prompt: (
                '{"german": "die Wolke", "italian": "la nuvola"}'
                if "Scelta di una parola" in prompt
                else "PAROLA DEL GIORNO TESTO"
                if "Parola del giorno" in prompt
                else "Il cane (der Hund) dorme (schlafen) nella "
                "casa (das Haus) grande (groß). ESERCIZIO TESTO"
            )
        )
        from types import SimpleNamespace
        with patch(
                "services.exercise_format.InputRichMessage",
                lambda html: SimpleNamespace(html=html)), \
                patch.object(bot_module, "bot", fake_bot), \
                patch.object(bot_module, "storage_service", storage), \
                patch.object(bot_module, "gemini_service", gemini), \
                patch.object(bot_module, "access_service", MagicMock()), \
                patch.object(bot_module, "save_last_run_date"), \
                patch.object(bot_module, "ensure_next_exercise_async"):
            bot_module.run_morning_task(chat_id=123, is_auto=is_auto)
        return sent, gemini

    def test_auto_word_before_exercise_with_level_framing(self):
        sent, gemini = self._run_task(is_auto=True)
        # word + exercise with sign-off, no separate prompt
        self.assertGreaterEqual(len(sent), 2)
        self.assertTrue(any("Gute Übersetzung!" in t for t in sent))
        self.assertFalse(any("Rispondi con la tua soluzione" in t
                             for t in sent))
        self.assertIn("PAROLA DEL GIORNO TESTO", sent[0])
        self.assertIn("ESERCIZIO TESTO", sent[1])
        prompts = [c.args[0] for c in gemini.generate_content.call_args_list]
        # Exercise prompt first (generation), word prompt second;
        # both framed for the DB level B1.
        self.assertTrue(all(
            "esame di certificazione di livello B1" in p
            for p in prompts
        ))

    def test_manual_traduzione_no_word_of_day(self):
        sent, gemini = self._run_task(is_auto=False)
        # exercise with sign-off only, no separate prompt
        self.assertGreaterEqual(len(sent), 1)
        self.assertTrue(any("Gute Übersetzung!" in t for t in sent))
        self.assertIn("ESERCIZIO TESTO", sent[0])
        prompts = [c.args[0] for c in gemini.generate_content.call_args_list]
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Parola del giorno", prompts[0])


if __name__ == "__main__":
    unittest.main()
