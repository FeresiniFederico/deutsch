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
    choose_word,
    parse_word_entries,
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


class TestChooseWord(unittest.TestCase):
    def test_seeded_choice_and_exclusion(self):
        entries = parse_word_entries(CONTEXT)
        first = choose_word(entries, rng=random.Random(42))
        self.assertEqual(
            first, choose_word(entries, rng=random.Random(42)),
        )
        for seed in range(20):
            chosen = choose_word(
                entries, exclude=first[0], rng=random.Random(seed),
            )
            self.assertNotEqual(chosen[0], first[0])

    def test_single_entry_exclusion_still_returns_it(self):
        entries = [("treu", "fedele")]
        self.assertEqual(
            choose_word(entries, exclude="treu",
                        rng=random.Random(1)),
            ("treu", "fedele"),
        )
        self.assertIsNone(choose_word([]))


def make_storage(last=None):
    storage = MagicMock()
    storage.get_last_word_of_day.return_value = last
    return storage


class TestSendWordOfDay(unittest.TestCase):
    def test_sends_and_records_word(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.return_value = (
            "🌅 <b>Parola del giorno</b> ..."
        )
        storage = make_storage()
        ok = send_word_of_day(
            bot, 123, storage, gemini, CONTEXT, "A2",
            "2026-12-15", rng=random.Random(7),
        )
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        self.assertEqual(
            bot.send_message.call_args.kwargs.get("parse_mode"),
            "HTML",
        )
        # Prompt carries teacher framing + chosen word.
        prompt = gemini.generate_content.call_args.args[0]
        self.assertIn("esame di certificazione di livello A2", prompt)
        self.assertIn("Etimologia", prompt)
        storage.set_last_word_of_day.assert_called_once()
        word, date_str, chat_id = (
            storage.set_last_word_of_day.call_args.args
        )
        self.assertIn(word, [e[0] for e in parse_word_entries(CONTEXT)])
        self.assertEqual((date_str, chat_id), ("2026-12-15", 123))

    def test_yesterdays_word_not_repeated(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.return_value = "testo"
        storage = make_storage(last=("der Bahnhof", "2026-12-14"))
        for seed in range(10):
            storage.set_last_word_of_day.reset_mock()
            send_word_of_day(
                bot, 123, storage, gemini, CONTEXT, "A1",
                "2026-12-15", rng=random.Random(seed),
            )
            self.assertNotEqual(
                storage.set_last_word_of_day.call_args.args[0],
                "der Bahnhof",
            )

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

    def test_empty_gemini_reply_skips(self):
        bot, gemini = MagicMock(), MagicMock()
        gemini.generate_content.return_value = "  "
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, CONTEXT, "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        bot.send_message.assert_not_called()

    def test_no_parseable_words_skips(self):
        bot, gemini = MagicMock(), MagicMock()
        ok = send_word_of_day(
            bot, 123, make_storage(), gemini, "solo prosa", "A1",
            "2026-12-15",
        )
        self.assertFalse(ok)
        gemini.generate_content.assert_not_called()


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
                "PAROLA DEL GIORNO TESTO"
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
