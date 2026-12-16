"""Performance/UX batch 2026-12-16: word pool, Ancora button,
always-ready text, exercise-only prompt/strip, lesson Quiz only.
"""
import json
import os
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts.templates import Prompts
from services.exercise_text import clean_exercise_text
from services.telegram_ux import lesson_buttons
from services.word_of_day import (
    ensure_word_pool,
    generate_word_pool,
    send_manual_word,
    take_pool_word,
)

TODAY = "2026-12-16"


def pool_entries(n=20):
    return [{"word": f"Wort{i}", "message": f"MSG {i}"}
            for i in range(1, n + 1)]


class FakePoolStorage:
    supports_word_pool = True
    supports_next_text = True

    def __init__(self):
        self.pool = {}
        self.index = {}
        self.next_text = {}
        self.last_word = {}

    def get_word_pool(self, date_str):
        return [{"idx": i + 1, **e}
                for i, e in enumerate(self.pool.get(date_str, []))]

    def claim_word_pool(self, date_str, claimed_by=""):
        return True

    def save_word_pool(self, date_str, entries):
        self.pool[date_str] = list(entries)

    def take_next_pool_word(self, chat_id, date_str):
        idx = (self.index.get(chat_id, 0) % 20) + 1
        self.index[chat_id] = idx
        entries = self.pool.get(date_str, [])
        if idx > len(entries):
            return None
        return {"idx": idx, **entries[idx - 1]}

    def get_last_word_of_day(self, chat_id=None):
        return self.last_word.get(chat_id)

    def set_last_word(self, word, chat_id=None):
        self.last_word[chat_id] = (word, None)

    def get_next_text(self, chat_id):
        return self.next_text.get(chat_id)

    def save_next_text(self, chat_id, text):
        self.next_text[chat_id] = {"text": text, "status": "ready"}

    def clear_next_text(self, chat_id):
        self.next_text.pop(chat_id, None)

    def mark_next_text_failed(self, chat_id, error=None):
        if self.next_text.get(chat_id, {}).get("status") != "ready":
            self.next_text[chat_id] = {
                "text": None, "status": "failed",
                "error_message": error,
            }

    def get_context(self, chat_id=None):
        return "der Hund = il cane"

    def get_user_level(self, chat_id=None):
        return "A2"


def batch_gemini(n=20, dup=False):
    gemini = MagicMock()
    items = [{"german": f"Wort{i}", "italian": f"parola{i}",
              "message": f"MSG {i}"} for i in range(1, n + 1)]
    if dup and items:
        items[-1] = dict(items[0])

    def generate(prompt):
        if "Pool giornaliero" in prompt:
            return json.dumps(items)
        if "Scelta di una parola" in prompt:
            return '{"german": "Ersatzwort", "italian": "sostituta"}'
        return "MSG ERSATZ"

    gemini.generate_content.side_effect = generate
    return gemini


class TestWordPool(unittest.TestCase):
    def test_batch_one_call_20_unique(self):
        gemini = batch_gemini()
        entries = generate_word_pool(gemini)
        self.assertEqual(len(entries), 20)
        self.assertEqual(gemini.generate_content.call_count, 1)

    def test_short_batch_topped_up(self):
        gemini = batch_gemini(n=19)
        entries = generate_word_pool(gemini)
        self.assertEqual(len(entries), 20)
        self.assertEqual(entries[-1]["word"], "Ersatzwort")

    def test_ensure_idempotent_and_take_wraps(self):
        storage = FakePoolStorage()
        gemini = batch_gemini()
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        calls = gemini.generate_content.call_count
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        self.assertEqual(gemini.generate_content.call_count, calls)
        words = [take_pool_word(storage, gemini, 1, TODAY)[0]
                 for _ in range(21)]
        self.assertEqual(words[0], "Wort1")
        self.assertEqual(words[19], "Wort20")
        self.assertEqual(words[20], "Wort1")  # wraps
        # Another user has an independent index.
        self.assertEqual(
            take_pool_word(storage, gemini, 2, TODAY)[0], "Wort1")

    def test_manual_word_uses_pool_no_generation(self):
        storage = FakePoolStorage()
        storage.save_word_pool(TODAY, pool_entries())
        gemini = MagicMock()
        bot = MagicMock()
        self.assertTrue(send_manual_word(
            bot, 1, storage, gemini, today_str=TODAY))
        gemini.generate_content.assert_not_called()
        self.assertIn("MSG 1", bot.send_message.call_args.args[1])

    def test_pool_prompt_level_independent(self):
        prompt = Prompts.word_pool(20)
        self.assertIn("20", prompt)
        self.assertNotIn("certificazione di livello", prompt)


class TestNextText(unittest.TestCase):
    def test_ready_consumed_and_replenished(self):
        from handlers import telegram as tg
        storage = FakePoolStorage()
        storage.save_next_text(1, "TESTO PRONTO")
        gemini = MagicMock()
        gemini.generate_content.return_value = "TESTO NUOVO"
        bot = MagicMock()
        with patch.object(tg, "ensure_next_text_async",
                          return_value=True) as ensure:
            tg.handle_text_command(bot, 1, storage, gemini)
        gemini.generate_content.assert_not_called()
        self.assertIn("TESTO PRONTO",
                      bot.send_message.call_args.args[1])
        self.assertNotIn(1, storage.next_text)
        ensure.assert_called_once()

    def test_missing_fallback_generates_and_queues(self):
        from handlers import telegram as tg
        storage = FakePoolStorage()
        gemini = MagicMock()
        gemini.generate_content.return_value = "TESTO FRESCO"
        bot = MagicMock()
        with patch.object(tg, "ensure_next_text_async",
                          return_value=True) as ensure:
            tg.handle_text_command(bot, 1, storage, gemini)
        self.assertIn("TESTO FRESCO",
                      bot.send_message.call_args.args[1])
        ensure.assert_called_once()

    def test_generation_failure_visible_not_empty(self):
        from handlers import telegram as tg
        storage = FakePoolStorage()
        gemini = MagicMock()
        gemini.generate_content.side_effect = RuntimeError("down")
        bot = MagicMock()
        tg.handle_text_command(bot, 1, storage, gemini)
        self.assertIn("text", bot.send_message.call_args.args[1])

    def test_async_store_and_duplicate_guard(self):
        from handlers import telegram as tg
        storage = FakePoolStorage()
        gemini = MagicMock()
        gemini.generate_content.return_value = "TESTO ASYNC"
        tg._generate_and_store_next_text(MagicMock(), 1, storage, gemini)
        self.assertEqual(storage.next_text[1]["status"], "ready")
        # Ready slot is not regenerated.
        tg._generate_and_store_next_text(MagicMock(), 1, storage, gemini)
        self.assertEqual(gemini.generate_content.call_count, 1)


class TestAncoraButtonAndLesson(unittest.TestCase):
    def test_correction_offers_ancora_button(self):
        from handlers.telegram import handle_student_solution
        bot = MagicMock()
        storage = MagicMock()
        storage.get_exercise.return_value = "ESERCIZIO"
        storage.get_user_level.return_value = "A2"
        gemini = MagicMock()
        gemini.generate_content.return_value = "CORREZIONE"
        with patch("handlers.telegram.get_streak",
                   return_value=(1, 1)), \
             patch("handlers.telegram.save_last_run_date"), \
             patch("handlers.telegram.update_progress_card"), \
             patch("handlers.telegram.InlineKeyboardButton") as btn:
            handle_student_solution(
                bot, 1, "soluzione", storage, gemini,
                on_correction_done=lambda cid: None)
        btn.assert_called_once()
        self.assertIn("Ancora", btn.call_args.args[0])
        self.assertEqual(btn.call_args.kwargs["callback_data"],
                         "ux:ancora")

    def test_lesson_only_quiz_button(self):
        with patch("services.telegram_ux.InlineKeyboardButton") as btn:
            lesson_buttons()
        btn.assert_called_once()
        self.assertIn("Quiz", btn.call_args.args[0])
        self.assertEqual(btn.call_args.kwargs["callback_data"],
                         "ux:quiz")


class TestExerciseOnlyText(unittest.TestCase):
    def test_prompt_strict_output_rule(self):
        for friday in (False, True):
            prompt = Prompts.daily_exercise("ctx", friday, level="A2")
            self.assertIn("ONLY and EXCLUSIVELY", prompt)
            self.assertIn("No title, no header, no introduction",
                          prompt)

    def test_strip_headers_keep_exercise(self):
        self.assertEqual(
            clean_exercise_text(
                "Ecco l'esercizio di oggi:\n\n"
                "Ieri (gestern) sono andato al mercato (der Markt)."),
            "Ieri (gestern) sono andato al mercato (der Markt).")
        self.assertEqual(
            clean_exercise_text(
                "# Esercizio del giorno\n**Testo da tradurre:**\n"
                "La casa (das Haus) è grande."),
            "La casa (das Haus) è grande.")
        self.assertEqual(
            clean_exercise_text("```\nCiao!\nTesto (der Text) qui.\n```"),
            "Testo (der Text) qui.")

    def test_real_first_sentence_kept(self):
        text = ("Buongiorno! Oggi parliamo del mercato "
                "(der Markt) e dei suoi banchi.")
        self.assertEqual(clean_exercise_text(text), text)
        text2 = "Ieri: una giornata strana (seltsam) al mercato."
        self.assertEqual(clean_exercise_text(text2), text2)


if __name__ == "__main__":
    unittest.main()
