"""Per-word spoiler post-processing + prompt wording tests."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts.templates import Prompts
from services.spoilers import (
    apply_daily_exercise_spoilers,
    apply_flashcard_spoilers,
    flatten_nested_spoilers,
    parenthetical_translations_to_spoilers,
    split_grouped_spoilers,
)


class ParentheticalConversionTests(unittest.TestCase):
    def test_each_translation_own_spoiler(self):
        text = "Ieri (gestern) alla stazione (der Bahnhof) perché (weil)."
        out = parenthetical_translations_to_spoilers(text)
        self.assertEqual(
            out,
            "Ieri <tg-spoiler>gestern</tg-spoiler> alla stazione "
            "<tg-spoiler>der Bahnhof</tg-spoiler> perché "
            "<tg-spoiler>weil</tg-spoiler>.",
        )

    def test_grammar_notes_untouched(self):
        text = (
            "Sono andato (Perfekt con sein) a casa "
            "(dativo dopo mit) nel 1914 (1914)."
        )
        out = parenthetical_translations_to_spoilers(text)
        self.assertIn("(Perfekt con sein)", out)
        self.assertIn("(dativo dopo mit)", out)
        self.assertIn("(1914)", out)
        self.assertNotIn("<tg-spoiler>", out)

    def test_long_explanation_untouched(self):
        text = "Frase (letteralmente: io sono andato a casa ieri sera)."
        self.assertEqual(
            parenthetical_translations_to_spoilers(text), text,
        )

    def test_inside_existing_spoiler_untouched(self):
        text = "ieri <tg-spoiler>gestern (avverbio)</tg-spoiler>"
        self.assertEqual(
            parenthetical_translations_to_spoilers(text), text,
        )

    def test_idempotent(self):
        text = "Ieri (gestern) tardi (verspätet)."
        once = apply_daily_exercise_spoilers(text)
        self.assertEqual(apply_daily_exercise_spoilers(once), once)


class GroupedAndNestedTests(unittest.TestCase):
    def test_grouped_flashcards_split_per_line(self):
        text = (
            "<tg-spoiler>essen - aß - gegessen\n"
            "das Haus\n"
            "der Bahnhof</tg-spoiler>"
        )
        out = split_grouped_spoilers(text)
        self.assertEqual(out.count("<tg-spoiler>"), 3)
        self.assertIn("<tg-spoiler>das Haus</tg-spoiler>", out)

    def test_single_line_spoiler_unchanged(self):
        text = "1. Mangiare\n<tg-spoiler>essen</tg-spoiler>"
        self.assertEqual(split_grouped_spoilers(text), text)

    def test_nested_flattened(self):
        text = "<tg-spoiler>esterno <tg-spoiler>interno</tg-spoiler></tg-spoiler>"
        out = flatten_nested_spoilers(text)
        self.assertEqual(out.count("<tg-spoiler>"), 1)
        self.assertIn("esterno interno", out)


class PipelineTests(unittest.TestCase):
    def test_daily_escapes_html_but_keeps_spoilers(self):
        text = "A < B & ieri (gestern)"
        out = apply_daily_exercise_spoilers(text)
        self.assertIn("A &lt; B &amp; ieri", out)
        self.assertIn("<tg-spoiler>gestern</tg-spoiler>", out)

    def test_flashcards_grouped_block_split_and_escaped(self):
        text = "<tg-spoiler>essen\nHaus & Hof</tg-spoiler>"
        out = apply_flashcard_spoilers(text)
        self.assertEqual(out.count("<tg-spoiler>"), 2)
        self.assertIn("Haus &amp; Hof", out)

    def test_empty_passthrough(self):
        self.assertEqual(apply_daily_exercise_spoilers(""), "")
        self.assertEqual(apply_flashcard_spoilers(""), "")


class PromptWordingTests(unittest.TestCase):
    def test_daily_prompt_asks_per_word_spoiler_not_parentheses(self):
        prompt = Prompts.daily_exercise("contesto", is_friday=False, level="A2")
        self.assertIn("<tg-spoiler>German Translation</tg-spoiler>", prompt)
        self.assertIn("NEVER group several translations", prompt)
        self.assertIn("NEVER put the German translation in parentheses", prompt)

    def test_flashcards_prompt_one_spoiler_per_card(self):
        prompt = Prompts.flashcards("contesto", level="A2")
        self.assertIn("Exactly ONE spoiler per flashcard", prompt)
        self.assertIn("NEVER wrap several flashcards", prompt)


if __name__ == "__main__":
    unittest.main()
