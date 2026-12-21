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
            Prompts.daily_exercise("der Hund = il cane", level="B1"),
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
            "der Hund = il cane", level="A2",
        )
        between = prompt.split("<parole_da_usare>")[1].split(
            "</parole_da_usare>")[0]
        self.assertIn("der Hund = il cane", between)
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
    def test_manual_word_system_picks_context_entry(self):
        bot = MagicMock()
        gemini = MagicMock()
        gemini.generate_content.return_value = (
            "✨ <b>Nuova parola</b> testo")
        storage = make_storage(last=("die Wolke", "2026-12-15"))
        storage.get_context.return_value = CONTEXT
        # Deterministic RNG: choose the personal entry.  The
        # merged context also contains common entries and a
        # duplicate der Bahnhof, collapsed by the parser.
        rng = MagicMock()
        rng.choice.side_effect = lambda entries: next(
            entry for entry in entries if entry["back"] == "treu")
        ok = send_manual_word(
            bot, 123, storage, gemini, "B1", rng=rng)
        self.assertTrue(ok)
        bot.send_message.assert_called_once()
        storage.get_context.assert_called_once_with(123)
        # Exactly one Gemini call: Gemini explains the selected
        # word, it is never asked to pick one.
        gemini.generate_content.assert_called_once()
        explain_prompt = gemini.generate_content.call_args.args[0]
        self.assertIn("Nuova parola", explain_prompt)
        self.assertIn("Parola tedesca: treu", explain_prompt)
        self.assertIn("Traduzione italiana: fedele", explain_prompt)
        self.assertIn("livello B1", explain_prompt)
        self.assertNotIn("Scelta di una parola", explain_prompt)
        # Value recorded, morning date untouched: the morning
        # word (already sent today) is not re-marked, and a
        # manual word before the morning run cannot suppress it.
        storage.set_last_word.assert_called_once_with("treu", 123)
        storage.set_last_word_of_day.assert_not_called()

    def test_manual_word_can_pick_common_entry(self):
        bot = MagicMock()
        gemini = MagicMock()
        gemini.generate_content.return_value = "✨ testo"
        storage = make_storage()
        storage.get_context.return_value = CONTEXT
        rng = MagicMock()
        rng.choice.side_effect = lambda entries: next(
            entry for entry in entries
            if entry["back"] == "die Krankenkasse")
        self.assertTrue(send_manual_word(
            bot, 123, storage, gemini, "A2", rng=rng))
        prompt = gemini.generate_content.call_args.args[0]
        self.assertIn("Parola tedesca: die Krankenkasse", prompt)
        self.assertIn("Traduzione italiana: la cassa malati", prompt)
        storage.set_last_word.assert_called_once_with(
            "die Krankenkasse", 123)

    def test_manual_word_unparseable_context_falls_back(self):
        bot = MagicMock()
        storage = make_storage(last=("die Wolke", "2026-12-14"))
        storage.get_context.return_value = "nessuna voce valida"
        gemini = gemini_picking([("der Blitz", "il fulmine")])
        self.assertTrue(
            send_manual_word(bot, 123, storage, gemini, "A1")
        )
        pick_prompt = gemini.generate_content.call_args_list[0].args[0]
        self.assertIn("Scelta di una parola", pick_prompt)
        self.assertIn("die Wolke", pick_prompt)
        storage.set_last_word.assert_called_once_with(
            "der Blitz", 123)

    def test_manual_word_failure_returns_false(self):
        bot, gemini = MagicMock(), MagicMock()
        storage = make_storage()
        storage.get_context.return_value = CONTEXT
        gemini.generate_content.side_effect = RuntimeError("quota")
        ok = send_manual_word(
            bot, 123, storage, gemini, "A1",
        )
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
        gemini = MagicMock()
        gemini.generate_content.return_value = (
            "✨ <b>Nuova parola</b> testo")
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
        self.assertTrue(any("Nuova parola" in t for t in texts))
        gemini.generate_content.assert_called_once()
        selected = storage.set_last_word.call_args.args[0]
        self.assertIn(selected, {
            "der Bahnhof",
            "hinzufügen (fügt hinzu)",
            "die Krankenkasse",
            "treu",
        })
        prompt = gemini.generate_content.call_args.args[0]
        self.assertIn(f"Parola tedesca: {selected}", prompt)
        self.assertNotIn("Scelta di una parola", prompt)

    def test_slash_word_command(self):
        bot, storage, gemini = self._dispatch("/word")
        gemini.generate_content.assert_called_once()
        storage.set_last_word.assert_called_once()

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
        with patch.object(bot_module, "bot", fake_bot), \
                patch.object(bot_module, "storage_service", storage), \
                patch.object(bot_module, "gemini_service", gemini), \
                patch.object(bot_module, "access_service", MagicMock()), \
                patch.object(bot_module, "save_last_run_date"), \
                patch.object(bot_module, "ensure_next_exercise_async"):
            bot_module.run_morning_task(chat_id=123, is_auto=is_auto)
        return sent, gemini

    def test_auto_word_before_exercise_with_level_framing(self):
        sent, gemini = self._run_task(is_auto=True)
        # word + exercise + traduzione-mode prompt (+ card)
        self.assertGreaterEqual(len(sent), 3)
        self.assertTrue(any("Traduco dopo" in t for t in sent))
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
        # exercise + traduzione-mode prompt (+ card)
        self.assertGreaterEqual(len(sent), 2)
        self.assertTrue(any("Traduco dopo" in t for t in sent))
        self.assertIn("ESERCIZIO TESTO", sent[0])
        prompts = [c.args[0] for c in gemini.generate_content.call_args_list]
        self.assertEqual(len(prompts), 1)
        self.assertNotIn("Parola del giorno", prompts[0])


if __name__ == "__main__":
    unittest.main()
