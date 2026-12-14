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
    generate_new_word_message,
    parse_word_entries,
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
            Prompts.daily_exercise("der Hund = il cane", False, level="B1"),
            Prompts.daily_exercise("der Hund = il cane", True, level="B1"),
            Prompts.flashcards("der Hund = il cane", level="B1"),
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
        # Friday context update copies between markers only, so
        # the teacher sentence must not be inside them (it would
        # otherwise be saved into the personal word list).
        prompt = Prompts.daily_exercise(
            "der Hund = il cane", True, level="A2",
        )
        between = prompt.split("** CONTEXT START**")[1].split(
            "** CONTEXT END **")[0]
        self.assertIn("der Hund = il cane", between)
        self.assertNotIn("insegnante", between)


class TestParseWordEntries(unittest.TestCase):
    def test_parses_equals_and_dash_dedupes_skips_headers(self):
        entries = parse_word_entries(CONTEXT)
        self.assertEqual(entries, [
            ("der Bahnhof", "la stazione"),
            ("hinzufügen (fügt hinzu)",
             "aggiungere (Verbo separabile)"),
            ("die Krankenkasse", "la cassa malati"),
            ("treu", "fedele"),
        ])

    def test_empty_context_no_entries(self):
        self.assertEqual(parse_word_entries(""), [])
        self.assertEqual(parse_word_entries(None), [])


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
    def test_sends_new_word_not_in_context_and_records(self):
        bot = MagicMock()
        gemini = gemini_picking([("der Schmetterling", "la farfalla")])
        storage = make_storage()
        ok = send_word_of_day(
            bot, 123, storage, gemini, CONTEXT, "A2", "2026-12-15",
        )
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        self.assertEqual(
            bot.send_message.call_args.kwargs.get("parse_mode"),
            "HTML",
        )
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("esame di certificazione di livello A2", pick_prompt)
        # Context words are the exclusion list.
        self.assertIn("der Bahnhof", pick_prompt)
        self.assertIn("treu", pick_prompt)
        explain_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("der Schmetterling", explain_prompt)
        self.assertIn("Etimologia", explain_prompt)
        storage.set_last_word_of_day.assert_called_once_with(
            "der Schmetterling", "2026-12-15", 123,
        )
        self.assertNotIn(
            "der Schmetterling",
            [e[0] for e in parse_word_entries(CONTEXT)],
        )

    def test_collision_with_context_retries_once(self):
        bot = MagicMock()
        # First pick is in the context (article differs), second new.
        gemini = gemini_picking([
            ("Bahnhof", "la stazione"),
            ("die Wolke", "la nuvola"),
        ])
        storage = make_storage()
        ok = send_word_of_day(
            bot, 123, storage, gemini, CONTEXT, "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        self.assertEqual(gemini.generate_content.call_count, 3)
        storage.set_last_word_of_day.assert_called_once_with(
            "die Wolke", "2026-12-15", 123,
        )

    def test_repeated_collision_gives_up_without_sending(self):
        bot = MagicMock()
        gemini = gemini_picking([
            ("treu", "fedele"), ("die Krankenkasse", "la cassa malati"),
        ])
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, CONTEXT, "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_yesterdays_word_excluded(self):
        bot = MagicMock()
        gemini = gemini_picking([("die Wolke", "la nuvola")])
        storage = make_storage(last=("der Regenbogen", "2026-12-14"))
        ok = send_word_of_day(
            bot, 123, storage, gemini, CONTEXT, "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("der Regenbogen", pick_prompt)

    def test_already_sent_today_skips(self):
        bot, gemini = MagicMock(), MagicMock()
        storage = make_storage(last=("treu", "2026-12-15"))
        ok = send_word_of_day(
            bot, 123, storage, gemini, CONTEXT, "A1", "2026-12-15",
        )
        self.assertFalse(ok)
        gemini.generate_content.assert_not_called()
        bot.send_message.assert_not_called()

    def test_gemini_failure_skips_without_raising(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.side_effect = RuntimeError("quota")
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, CONTEXT, "A1",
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
            bot, 123, make_storage(), gemini, CONTEXT, "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_empty_context_still_teaches_new_word(self):
        bot = MagicMock()
        gemini = gemini_picking([("die Wolke", "la nuvola")])
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, "", "A1", "2026-12-15",
        )
        self.assertTrue(ok)
        bot.send_message.assert_called_once()


class TestManualWord(unittest.TestCase):
    def test_manual_word_new_not_in_context_records_value_only(self):
        bot = MagicMock()
        gemini = gemini_picking(
            [("der Schmetterling", "la farfalla")],
            explanation="✨ <b>Nuova parola</b> testo",
        )
        storage = make_storage(last=("die Wolke", "2026-12-15"))
        ok = send_manual_word(bot, 123, storage, gemini, CONTEXT, "B1")
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        explain_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("Nuova parola", explain_prompt)
        self.assertIn("livello B1", explain_prompt)
        # Value recorded, morning date untouched: the morning
        # word (already sent today) is not re-marked, and a
        # manual word before the morning run cannot suppress it.
        storage.set_last_word.assert_called_once_with(
            "der Schmetterling", 123,
        )
        storage.set_last_word_of_day.assert_not_called()

    def test_manual_word_repeatable_excludes_previous(self):
        bot = MagicMock()
        storage = make_storage(last=("die Wolke", "2026-12-14"))
        gemini = gemini_picking([("der Blitz", "il fulmine")])
        self.assertTrue(
            send_manual_word(bot, 123, storage, gemini, CONTEXT, "A1")
        )
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("die Wolke", pick_prompt)

    def test_manual_word_failure_returns_false(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.side_effect = RuntimeError("quota")
        ok = send_manual_word(
            bot, 123, make_storage(), gemini, CONTEXT, "A1",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_generate_raises_on_unusable_pick(self):
        gemini = MagicMock()
        gemini.generate_content.return_value = "nessun json"
        with self.assertRaises(ValueError):
            generate_new_word_message(gemini, CONTEXT, "A1")


class TestWordCommandRouting(unittest.TestCase):
    def _dispatch(self, text, in_conversation=False):
        from handlers.telegram import register_handlers
        from services.access import DefaultAccessService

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
        gemini = gemini_picking([("die Wolke", "la nuvola")])
        register_handlers(
            bot, storage, gemini, MagicMock(),
            access=DefaultAccessService(),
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

    def test_word_command_sends_new_word(self):
        bot, storage, _gemini = self._dispatch("word")
        texts = [c.args[1] for c in bot.send_message.call_args_list
                 if len(c.args) > 1]
        self.assertTrue(any("Parola" in t for t in texts))
        storage.set_last_word.assert_called_once_with("die Wolke", 123)

    def test_slash_word_command(self):
        bot, storage, _gemini = self._dispatch("/word")
        storage.set_last_word.assert_called_once_with("die Wolke", 123)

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
        storage = MagicMock()
        storage.get_context.return_value = CONTEXT
        storage.get_user_level.return_value = "B1"
        storage.get_last_word_of_day.return_value = None
        gemini = MagicMock()
        gemini.generate_content.side_effect = (
            lambda prompt: (
                '{"german": "die Wolke", "italian": "la nuvola"}'
                if "Scelta di una parola nuova" in prompt
                else "PAROLA DEL GIORNO TESTO"
                if "Parola del giorno" in prompt
                else "ESERCIZIO TESTO"
            )
        )
        with patch.object(bot_module, "bot", fake_bot), \
                patch.object(bot_module, "storage_service", storage), \
                patch.object(bot_module, "gemini_service", gemini), \
                patch.object(bot_module, "access_service", MagicMock()), \
                patch.object(bot_module, "payment_service", MagicMock()), \
                patch.object(bot_module, "send_payment_request"), \
                patch.object(
                    bot_module, "exit_conversation_for_daily_exercise",
                ), \
                patch.object(bot_module, "save_last_run_date"):
            bot_module.run_morning_task(chat_id=123, is_auto=is_auto)
        return sent, gemini

    def test_auto_word_before_exercise_with_level_framing(self):
        sent, gemini = self._run_task(is_auto=True)
        self.assertEqual(len(sent), 2)
        self.assertIn("PAROLA DEL GIORNO TESTO", sent[0])
        self.assertIn("ESERCIZIO TESTO", sent[1])
        prompts = [c.args[0] for c in gemini.generate_content.call_args_list]
        # Exercise prompt first (generation), word prompt second;
        # both framed for the DB level B1.
        self.assertTrue(all(
            "esame di certificazione di livello B1" in p
            for p in prompts
        ))

    def test_manual_ancora_no_word_of_day(self):
        sent, gemini = self._run_task(is_auto=False)
        self.assertEqual(len(sent), 1)
        self.assertIn("ESERCIZIO TESTO", sent[0])
        prompts = [c.args[0] for c in gemini.generate_content.call_args_list]
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Parola del giorno", prompts[0])


if __name__ == "__main__":
    unittest.main()
