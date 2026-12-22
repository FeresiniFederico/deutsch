"""Traduzione exercise: 10 sampled words, structured prompt,
Italian + gloss validation with one retry.

The full learning context is large and mostly German; sending
it whole made Gemini write the exercise in German instead of
Italian (Federico, 2026-12-20). Only 10 random
``word = translation`` entries go to the LLM now, the prompt
is structured Italian with a JSON output schema, and a
clearly German reply is retried once. Every noun, verb and
adjective must carry its German equivalent in parentheses;
a sparsely glossed reply is likewise retried once
(Federico, 2026-12-21 regression).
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
from services.exercise_text import (
    has_enough_german_glosses,
    is_probably_german,
    parse_exercise_reply,
)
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
    "Ieri sono (sein) andato (gehen) al mercato (der Markt) "
    "e ho (haben) comprato (kaufen) il pane (das Brot) "
    "perché era (sein) fresco (frisch) e il sole (die Sonne) "
    "splendeva (scheinen) sulla piazza (der Platz)."
)
# The 2026-12-21 regression shape: Italian, but only a few
# words carry their German equivalent.
SPARSE_TEXT = (
    "Ieri sono andato al mercato e ho comprato il pane "
    "perché era fresco e il sole splendeva (scheinen) "
    "sulla piazza."
)


class TestSampling(unittest.TestCase):
    def test_samples_exactly_10_without_replacement(self):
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
        self.assertIn('"scenario"', prompt)
        self.assertIn("SOLO con un oggetto JSON", prompt)

    def test_prompt_free_topic_no_historical_request(self):
        prompt = Prompts.daily_exercise(
            "der Hund = il cane", level="A2")
        self.assertNotIn("Ispirazione storica", prompt)
        self.assertNotIn("Basa la storia", prompt)
        self.assertIn("Scegli", prompt)
        self.assertIn("liberamente l'argomento", prompt)
        self.assertNotIn("non deve", prompt)
        self.assertNotIn("evento storico", prompt)
        # DB level is sent in teacher sentence and task.
        self.assertIn("certificazione di livello A2", prompt)
        self.assertIn("studente di livello A2", prompt)

    def test_prompt_coherence_contract(self):
        prompt = Prompts.daily_exercise(
            "der Hund = il cane", level="A2")
        # 2026-12-22: 20 mandatory unrelated words made word
        # salad. At least 8 of 10, skip ill-fitting words,
        # one situation, same people, logical order, hidden
        # scenario plan, final coherence self-check.
        self.assertIn("almeno 8 di queste parole", prompt)
        self.assertNotIn("di tutte queste parole", prompt)
        self.assertIn("NON forzarla", prompt)
        self.assertIn("UNA sola situazione", prompt)
        self.assertIn("stesse persone", prompt)
        self.assertIn("senza salti di", prompt)
        self.assertIn("Controllo finale di coerenza", prompt)
        self.assertEqual(EXERCISE_WORD_COUNT, 10)

    def test_prompt_glosses_every_noun_verb_adjective(self):
        prompt = Prompts.daily_exercise(
            "der Hund = il cane", level="B1")
        # Every occurrence, no cap (2026-12-21 regression:
        # the prompt used to allow at most 5 new words).
        self.assertIn("dopo OGNI sostantivo, OGNI verbo e OGNI", prompt)
        self.assertIn("Non c'è un", prompt)
        self.assertIn("numero massimo di equivalenti", prompt)
        self.assertNotIn("al massimo 5", prompt)
        # Forms: noun with article, nominative singular;
        # verb infinitive; adjective base form.
        self.assertIn("nominativo singolare", prompt)
        self.assertIn("Verbi: infinito, mai coniugato", prompt)
        self.assertIn("Aggettivi: forma base", prompt)
        # The example itself is fully glossed.
        self.assertIn("mercato (der Markt)", prompt)
        self.assertIn("volevamo (wollen)", prompt)
        self.assertIn("fresco (frisch)", prompt)
        self.assertIn("vecchie (alt)", prompt)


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

    def test_gloss_density(self):
        self.assertTrue(has_enough_german_glosses(ITALIAN_TEXT))
        self.assertFalse(has_enough_german_glosses(SPARSE_TEXT))
        self.assertFalse(has_enough_german_glosses(""))
        self.assertFalse(has_enough_german_glosses(
            "Il cane dorme nella casa grande."))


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

    def test_sparse_glosses_retried_once_then_glossed(self):
        content, gemini = self._generate([
            json.dumps({"italian_text": SPARSE_TEXT,
                        "used_words": []}),
            json.dumps({"italian_text": ITALIAN_TEXT,
                        "used_words": []}),
        ])
        self.assertEqual(content.exercise_text, ITALIAN_TEXT)
        self.assertEqual(gemini.generate_content.call_count, 2)
        retry_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("mancavano quasi tutti gli equivalenti",
                      retry_prompt)
        self.assertIn("OGNI sostantivo", retry_prompt)

    def test_two_sparse_replies_raise(self):
        with self.assertRaises(ValueError):
            self._generate([
                json.dumps({"italian_text": SPARSE_TEXT,
                            "used_words": []}),
                json.dumps({"italian_text": SPARSE_TEXT,
                            "used_words": []}),
            ])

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
