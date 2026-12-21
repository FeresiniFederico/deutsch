"""Performance/UX batch 2026-12-16: word pool, Traduzione button,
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
from services.word_of_day import (
    ensure_word_pool,
    generate_word_pool,
    select_word_pool_entries,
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

    def get_level_contexts(self):
        # Six entries per seeded level; C1/C2 still placeholders.
        contexts = {}
        for level in ("A1", "A2", "B1", "B2"):
            contexts[level] = "\n".join(
                f"{level}Wort{i} = parola {level} {i}"
                for i in range(1, 7))
        contexts["C1"] = "TBD: word list to be authored."
        contexts["C2"] = "TBD: word list to be authored."
        return contexts

    def take_next_pool_word(self, chat_id, date_str):
        entries = self.pool.get(date_str, [])
        if not entries:
            return None
        idx = (self.index.get(chat_id, 0) % len(entries)) + 1
        self.index[chat_id] = idx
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


def batch_gemini(omit_last=False):
    """Gemini mock explaining exactly the selected pool words.

    Parses the numbered selected entries out of the batch
    prompt and returns one message per word, like the real
    model is instructed to.  ``omit_last`` drops the final
    entry to exercise the individual top-up path.
    """
    import re
    gemini = MagicMock()

    def generate(prompt):
        if "Pool giornaliero" in prompt:
            selected = re.findall(
                r"^\d+\. \[(\w+)\] (.+?) = (.+)$",
                prompt, flags=re.MULTILINE)
            items = [
                {"german": german, "italian": italian,
                 "message": f"MSG {german}"}
                for _level, german, italian in selected
            ]
            if omit_last and items:
                items = items[:-1]
            return json.dumps(items)
        return "MSG TOPUP"

    gemini.generate_content.side_effect = generate
    return gemini


class TestWordPool(unittest.TestCase):
    def test_selection_five_per_available_level_shuffled(self):
        import random
        from collections import Counter
        storage = FakePoolStorage()
        selected = select_word_pool_entries(
            storage.get_level_contexts(), rng=random.Random(7))
        # A1/A2/B1/B2 seeded, C1/C2 placeholders skipped.
        self.assertEqual(len(selected), 20)
        self.assertEqual(
            Counter(e["level"] for e in selected),
            {"A1": 5, "A2": 5, "B1": 5, "B2": 5},
        )
        self.assertEqual(
            len({e["german"] for e in selected}), 20)
        # Shuffled: not grouped level by level.
        levels = [e["level"] for e in selected]
        self.assertNotEqual(levels, sorted(levels))

    def test_selection_dedupes_across_levels(self):
        import random
        contexts = {
            "A1": "\n".join(
                ["der Hund = il cane"]
                + [f"A1Wort{i} = p{i}" for i in range(5)]),
            "A2": "\n".join(
                ["der Hund = il cane"]
                + [f"A2Wort{i} = p{i}" for i in range(5)]),
        }
        selected = select_word_pool_entries(
            contexts, rng=random.Random(3))
        germans = [e["german"] for e in selected]
        self.assertEqual(germans.count("der Hund"), 1)
        self.assertEqual(len(selected), 10)

    def test_batch_one_call_explains_selected_only(self):
        storage = FakePoolStorage()
        import random
        selected = select_word_pool_entries(
            storage.get_level_contexts(), rng=random.Random(11))
        gemini = batch_gemini()
        entries = generate_word_pool(gemini, selected)
        self.assertEqual(len(entries), 20)
        self.assertEqual(gemini.generate_content.call_count, 1)
        # System-selected words and shuffled order preserved.
        self.assertEqual(
            [e["word"] for e in entries],
            [e["german"] for e in selected],
        )
        prompt = gemini.generate_content.call_args.args[0]
        self.assertIn("Non\nscegliere altre parole", prompt)

    def test_short_batch_topped_up_for_selected_word(self):
        storage = FakePoolStorage()
        import random
        selected = select_word_pool_entries(
            storage.get_level_contexts(), rng=random.Random(11))
        gemini = batch_gemini(omit_last=True)
        entries = generate_word_pool(gemini, selected)
        self.assertEqual(len(entries), 20)
        self.assertEqual(entries[-1]["word"], selected[-1]["german"])
        self.assertEqual(entries[-1]["message"], "MSG TOPUP")
        # Batch + one individual explanation; no word-pick call.
        self.assertEqual(gemini.generate_content.call_count, 2)
        topup_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn(selected[-1]["german"], topup_prompt)
        self.assertNotIn("Scelta di una parola", topup_prompt)

    def test_ensure_idempotent_and_take_wraps(self):
        storage = FakePoolStorage()
        gemini = batch_gemini()
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        calls = gemini.generate_content.call_count
        self.assertEqual(calls, 1)
        self.assertTrue(ensure_word_pool(storage, gemini, TODAY))
        self.assertEqual(gemini.generate_content.call_count, calls)
        words = [take_pool_word(storage, gemini, 1, TODAY)[0]
                 for _ in range(21)]
        self.assertEqual(len(set(words[:20])), 20)
        self.assertEqual(words[20], words[0])  # wraps
        # Another user has an independent index.
        self.assertEqual(
            take_pool_word(storage, gemini, 2, TODAY)[0], words[0])

    def test_manual_word_uses_pool_no_generation(self):
        storage = FakePoolStorage()
        storage.save_word_pool(TODAY, pool_entries())
        gemini = MagicMock()
        bot = MagicMock()
        self.assertTrue(send_manual_word(
            bot, 1, storage, gemini, today_str=TODAY))
        gemini.generate_content.assert_not_called()
        self.assertIn("MSG 1", bot.send_message.call_args.args[1])
        self.assertEqual(storage.index[1], 1)
        self.assertEqual(storage.last_word[1], ("Wort1", None))

    def test_pool_prompt_lists_selected_entries(self):
        selected = [
            {"level": "A1", "german": "der Hund",
             "italian": "il cane"},
            {"level": "B2", "german": "die Verantwortung",
             "italian": "la responsabilità"},
        ]
        prompt = Prompts.word_pool(selected)
        self.assertIn("[A1] der Hund = il cane", prompt)
        self.assertIn("[B2] die Verantwortung", prompt)
        self.assertIn("Non", prompt)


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


class TestTraduzioneButtonAndLesson(unittest.TestCase):
    def test_correction_ends_with_traduzione_keyboard(self):
        # Typing the answer replaced the button area with the
        # system keyboard; the final correction message must
        # carry the traduzione reply keyboard (Nuovo esercizio
        # / Traduco dopo) as last markup, no inline button.
        # Exercise is claimed/cleared before the correction is
        # sent, so a fast follow-up is not re-corrected.
        from handlers.telegram import handle_student_solution
        bot = MagicMock()
        storage = MagicMock()
        storage.get_exercise.return_value = "ESERCIZIO"
        storage.get_user_level.return_value = "A2"
        gemini = MagicMock()
        gemini.generate_content.return_value = "CORREZIONE"
        order = []
        storage.clear_current_exercise.side_effect = (
            lambda cid: order.append("clear"))
        bot.send_message.side_effect = (
            lambda *a, **k: order.append(("send", a, k)))
        with patch("handlers.telegram.get_streak",
                   return_value=(1, 1)), \
             patch("handlers.telegram.save_last_run_date"), \
             patch("handlers.telegram.update_progress_card"), \
             patch("handlers.telegram.send_long_message",
                   side_effect=lambda **k: order.append("correction")), \
             patch("handlers.telegram.traduzione_keyboard",
                   return_value="TRADUZIONE_KB") as kb:
            handle_student_solution(
                bot, 1, "soluzione", storage, gemini,
                on_correction_done=lambda cid: None)
        self.assertLess(order.index("clear"),
                        order.index("correction"))
        sends = [o for o in order if isinstance(o, tuple)]
        last_kwargs = sends[-1][2]
        # Labels themselves are serialization-tested in
        # test_telegram_ux; here: keyboard is last markup.
        kb.assert_called()
        self.assertEqual(last_kwargs["reply_markup"],
                         "TRADUZIONE_KB")


class TestExerciseOnlyText(unittest.TestCase):
    def test_prompt_strict_output_rule(self):
        prompt = Prompts.daily_exercise("ctx", level="A2")
        if True:
            self.assertIn("IN ITALIANO", prompt)
            self.assertIn("NON in tedesco", prompt)
            self.assertIn('"italian_text"', prompt)
            self.assertIn("SOLO con un oggetto JSON", prompt)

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
