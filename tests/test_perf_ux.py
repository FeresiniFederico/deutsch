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
from services import word_of_day
from services.word_of_day import (
    ensure_word_queue,
    generate_word_explanations,
    select_word_queue_entries,
    send_manual_word,
    take_queue_word,
)

TODAY = "2026-12-16"


def pool_entries(n=20):
    return [{"word": f"Wort{i}", "message": f"MSG {i}"}
            for i in range(1, n + 1)]


class FakePoolStorage:
    supports_word_queue = True
    supports_next_text = True

    def __init__(self):
        self.queue = []
        self.counter = 0
        self.next_id = 1
        self.claim = True
        self.next_text = {}
        self.last_word = {}

    def get_level_contexts(self):
        contexts = {}
        for level in ("A1", "A2", "B1", "B2"):
            contexts[level] = "\n".join(
                f"{level}Wort{i} = parola {level} {i}"
                for i in range(1, 61))
        contexts["C1"] = "TBD: word list to be authored."
        contexts["C2"] = "TBD: word list to be authored."
        return contexts

    def get_word_queue_status(self):
        max_id = self.queue[-1]["id"] if self.queue else 0
        return {"counter": self.counter, "max_id": max_id,
                "remaining": max(0, max_id - self.counter),
                "total": len(self.queue)}

    def get_word_queue_words(self):
        return [e["word"] for e in self.queue]

    def claim_word_queue_refill(self, claimed_by=""):
        return self.claim

    def append_word_queue(self, entries):
        for entry in entries:
            self.queue.append({"id": self.next_id, **entry})
            self.next_id += 1

    def prune_word_queue(self, keep_behind=100):
        before = len(self.queue)
        self.queue = [e for e in self.queue
                      if e["id"] > self.counter - keep_behind]
        return before - len(self.queue)

    def take_next_queue_word(self):
        status = self.get_word_queue_status()
        if self.counter >= status["max_id"]:
            return None
        self.counter += 1
        entry = next(e for e in self.queue
                     if e["id"] == self.counter)
        return {**entry,
                "remaining": status["max_id"] - self.counter}

    def take_reservoir_queue_word(self):
        if not self.queue:
            return None
        return {**self.queue[0], "remaining": 0}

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
        if "Pool di parole" in prompt:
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


class TestWordQueue(unittest.TestCase):
    def test_selection_25_per_available_level_shuffled(self):
        import random
        from collections import Counter
        storage = FakePoolStorage()
        selected = select_word_queue_entries(
            storage.get_level_contexts(), rng=random.Random(7))
        self.assertEqual(len(selected), 100)
        self.assertEqual(
            Counter(e["level"] for e in selected),
            {"A1": 25, "A2": 25, "B1": 25, "B2": 25},
        )
        self.assertEqual(len({e["german"] for e in selected}), 100)
        levels = [e["level"] for e in selected]
        self.assertNotEqual(levels, sorted(levels))

    def test_selection_excludes_retained_and_dedupes(self):
        import random
        contexts = {
            "A1": "\n".join(
                ["der Hund = il cane"]
                + [f"A1Wort{i} = p{i}" for i in range(10)]),
            "A2": "\n".join(
                ["der Hund = il cane"]
                + [f"A2Wort{i} = p{i}" for i in range(10)]),
        }
        selected = select_word_queue_entries(
            contexts, rng=random.Random(3), target=10,
            exclude_words=["A1Wort0", "A2Wort0"])
        germans = [e["german"] for e in selected]
        self.assertEqual(len(selected), 10)
        self.assertEqual(germans.count("der Hund"), 1)
        self.assertNotIn("A1Wort0", germans)
        self.assertNotIn("A2Wort0", germans)

    def test_batch_chunk_explains_selected_only(self):
        storage = FakePoolStorage()
        import random
        selected = select_word_queue_entries(
            storage.get_level_contexts(), rng=random.Random(11),
            target=20)
        gemini = batch_gemini()
        entries = generate_word_explanations(gemini, selected)
        self.assertEqual(len(entries), 20)
        self.assertEqual(gemini.generate_content.call_count, 1)
        self.assertEqual(
            [e["word"] for e in entries],
            [e["german"] for e in selected],
        )
        self.assertEqual(
            [e["level"] for e in entries],
            [e["level"] for e in selected],
        )

    def test_bootstrap_appends_100_in_chunks_idempotent(self):
        storage = FakePoolStorage()
        gemini = batch_gemini()
        self.assertTrue(ensure_word_queue(storage, gemini))
        self.assertEqual(len(storage.queue), 100)
        self.assertEqual(gemini.generate_content.call_count, 5)
        self.assertTrue(ensure_word_queue(storage, gemini))
        self.assertEqual(gemini.generate_content.call_count, 5)
        self.assertEqual(len(storage.queue), 100)

    def test_counter_global_monotonic_and_refill_at_20(self):
        storage = FakePoolStorage()
        gemini = batch_gemini()
        ensure_word_queue(storage, gemini)
        with patch.object(word_of_day, "trigger_word_queue_refill") as trig:
            words = [take_queue_word(storage, gemini)[0]
                     for _ in range(80)]
        self.assertEqual(len(set(words)), 80)
        self.assertEqual(storage.counter, 80)
        trig.assert_called()  # remaining hit 20
        # Refill appends; counter does not reset.
        self.assertTrue(ensure_word_queue(storage, gemini))
        self.assertEqual(storage.get_word_queue_status()["remaining"], 120)
        with patch.object(word_of_day, "trigger_word_queue_refill"):
            take_queue_word(storage, gemini)
        self.assertEqual(storage.counter, 81)

    def test_exhausted_serves_reservoir_counter_unchanged(self):
        storage = FakePoolStorage()
        storage.append_word_queue(pool_entries(3))
        storage.counter = 3
        gemini = MagicMock()
        with patch.object(word_of_day, "trigger_word_queue_refill") as trig:
            word, message = take_queue_word(storage, gemini)
        self.assertEqual(word, "Wort1")
        self.assertEqual(storage.counter, 3)
        gemini.generate_content.assert_not_called()
        trig.assert_called_once()

    def test_manual_word_uses_queue_no_generation(self):
        storage = FakePoolStorage()
        storage.append_word_queue(pool_entries(100))
        gemini = MagicMock()
        bot = MagicMock()
        self.assertTrue(send_manual_word(bot, 1, storage, gemini))
        gemini.generate_content.assert_not_called()
        self.assertIn("MSG 1", bot.send_message.call_args.args[1])
        self.assertEqual(storage.counter, 1)
        self.assertEqual(storage.last_word[1], ("Wort1", None))

    def test_queue_prompt_lists_selected_entries(self):
        selected = [
            {"level": "A1", "german": "der Hund",
             "italian": "il cane"},
            {"level": "B2", "german": "die Verantwortung",
             "italian": "la responsabilità"},
        ]
        prompt = Prompts.word_queue(selected)
        self.assertIn("[A1] der Hund = il cane", prompt)
        self.assertIn("[B2] die Verantwortung", prompt)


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
        prompt = Prompts.daily_exercise(["Titolo"], theme="il mercato", level="A2")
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
