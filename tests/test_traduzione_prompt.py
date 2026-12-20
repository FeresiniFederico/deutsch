"""Traduzione exercise: 20 sampled words, structured prompt,
Italian validation with one retry (Federico, 2026-12-20).

The full learning context is large and mostly German; sending
it whole made Gemini write the exercise in German instead of
Italian. Only 20 random ``word = translation`` entries go to
the LLM now, the prompt is structured Italian with a JSON
output schema, and a clearly German reply is retried once.
"""
import json
import os
import random
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts import Prompts
from services.exercise_text import is_probably_german, parse_exercise_reply
from services.word_list import (
    EXERCISE_WORD_COUNT,
    format_word_entries,
    sample_context_words,
)

CONTEXT = "\n".join(
    f"das Wort{i} = la parola{i}" for i in range(100)
)
GERMAN_TEXT = (
    "Gestern bin ich auf den Markt gegangen und habe Brot "
    "gekauft, weil es frisch war und die Sonne geschienen hat."
)
ITALIAN_TEXT = (
    "Ieri sono andato al mercato e ho comprato il pane "
    "perché era fresco e il sole splendeva sulla piazza."
)


class TestSampling(unittest.TestCase):
    def test_samples_exactly_20_without_replacement(self):
        sampled = sample_context_words(
            CONTEXT, rng=random.Random(42))
        self.assertEqual(len(sampled), EXERCISE_WORD_COUNT)
        self.assertEqual(
            len({e["back"] for e in sampled}), EXERCISE_WORD_COUNT)

    def test_small_context_samples_everything(self):
        sampled = sample_context_words(
            "der Hund = il cane\ntreu = fedele",
            rng=random.Random(1))
        self.assertEqual(len(sampled), 2)

    def test_prompt_contains_only_sampled_words(self):
        sampled = sample_context_words(
            CONTEXT, rng=random.Random(42))
        prompt = Prompts.daily_exercise(
            format_word_entries(sampled), level="B1")
        for entry in sampled:
            self.assertIn(entry["back"], prompt)
        unsampled = [
            f"das Wort{i}" for i in range(100)
            if f"das Wort{i}" not in {e["back"] for e in sampled}
        ]
        for word in unsampled:
            self.assertNotIn(f"\n{word} = ", prompt)

    def test_prompt_is_structured_italian_json(self):
        prompt = Prompts.daily_exercise(
            "der Hund = il cane", level="B1")
        self.assertIn("*** Compito ***", prompt)
        self.assertIn("IN ITALIANO", prompt)
        self.assertIn("NON in tedesco", prompt)
        self.assertIn("<parole_da_usare>", prompt)
        self.assertIn('"italian_text"', prompt)
        self.assertIn('"used_words"', prompt)
        self.assertIn("SOLO con un oggetto JSON", prompt)


class TestReplyValidation(unittest.TestCase):
    def test_parses_json_reply(self):
        reply = json.dumps({
            "italian_text": ITALIAN_TEXT,
            "used_words": ["der Markt"],
        })
        self.assertEqual(parse_exercise_reply(reply), ITALIAN_TEXT)

    def test_plain_italian_reply_still_accepted(self):
        self.assertEqual(
            parse_exercise_reply(ITALIAN_TEXT), ITALIAN_TEXT)

    def test_json_without_text_is_empty(self):
        self.assertEqual(parse_exercise_reply('{"used_words": []}'), "")
        self.assertEqual(parse_exercise_reply(""), "")

    def test_german_detected_italian_not(self):
        self.assertTrue(is_probably_german(GERMAN_TEXT))
        self.assertFalse(is_probably_german(ITALIAN_TEXT))
        # Parenthetical German equivalents are allowed.
        self.assertFalse(is_probably_german(
            ITALIAN_TEXT + " (der Markt, das Brot, die Sonne)"))


class TestGenerationRetry(unittest.TestCase):
    def _generate(self, replies):
        import bot as bot_module

        storage = MagicMock()
        storage.get_context.return_value = CONTEXT
        storage.get_user_level.return_value = "B1"
        gemini = MagicMock()
        gemini.generate_content.side_effect = replies
        with patch.object(bot_module, "storage_service", storage), \
                patch.object(bot_module, "gemini_service", gemini):
            content = bot_module.generate_daily_content(
                123, today_str="2026-12-20", include_word=False)
        return content, gemini

    def test_german_reply_retried_once_then_italian(self):
        content, gemini = self._generate([
            json.dumps({"italian_text": GERMAN_TEXT,
                        "used_words": []}),
            json.dumps({"italian_text": ITALIAN_TEXT,
                        "used_words": []}),
        ])
        self.assertEqual(content.exercise_text, ITALIAN_TEXT)
        self.assertEqual(gemini.generate_content.call_count, 2)
        retry_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("ATTENZIONE", retry_prompt)
        self.assertIn("IN ITALIANO", retry_prompt)

    def test_prompt_sent_has_only_20_words(self):
        _content, gemini = self._generate([
            json.dumps({"italian_text": ITALIAN_TEXT,
                        "used_words": []}),
        ])
        prompt = gemini.generate_content.call_args.args[0]
        block = prompt.split("<parole_da_usare>")[1].split(
            "</parole_da_usare>")[0]
        lines = [l for l in block.splitlines() if " = " in l]
        self.assertEqual(len(lines), EXERCISE_WORD_COUNT)

    def test_two_german_replies_raise(self):
        with self.assertRaises(ValueError):
            self._generate([
                json.dumps({"italian_text": GERMAN_TEXT,
                            "used_words": []}),
                json.dumps({"italian_text": GERMAN_TEXT,
                            "used_words": []}),
            ])


if __name__ == "__main__":
    unittest.main()
