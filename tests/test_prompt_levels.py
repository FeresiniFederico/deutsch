"""
Regression tests: no hardcoded CEFR level in AI prompts.

The level framing every prompt comes from the user's DB row
(``users.level_code``) via ``storage.get_user_level``; the Sheets
rollback uses the configurable ``DEFAULT_LEVEL`` (default A1).
A hardcoded level (historically A2) in a prompt template would
silently override the DB, so these tests render every prompt at
A1 and B1 and assert the requested level is present and "A2"
never leaks in, and that the template source itself carries no
hardcoded "A2" at all.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts import Prompts
from services.oracle_storage import default_level_context

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTEXT = "der Hund = il cane\ntreu = fedele"


def render_all_prompts(level):
    """Every AI prompt, rendered at ``level`` with neutral inputs."""
    return {
        "teacher_sentence": Prompts.teacher_sentence(level),
        "word_of_day": Prompts.word_of_day("der Hund", "il cane", level),
        "new_word_pick": Prompts.new_word_pick(level, avoid_word="der Hund"),
        "audio_translation": Prompts.audio_translation(CONTEXT, level),
        "daily_exercise": Prompts.daily_exercise(CONTEXT, False, level),
        "daily_exercise_friday": Prompts.daily_exercise(CONTEXT, True, level),
        "flashcards": Prompts.flashcards(CONTEXT, level),
        "exercise_correction": Prompts.exercise_correction(
            CONTEXT, "Ich habe ein Hund.", level),
        "correction_study_guide_html": Prompts.correction_study_guide_html(
            CONTEXT, "Ich habe ein Hund.", "Correzione: einen Hund.", level),
        "conversation_start": Prompts.conversation_start(
            CONTEXT, "al caffè", level),
        "conversation_start_empty": Prompts.conversation_start(
            "", "al caffè", level),
        "conversation_reply": Prompts.conversation_reply(
            CONTEXT, "[]", "Ein Kaffee, bitte.", level),
        "conversation_reply_empty": Prompts.conversation_reply(
            "", "[]", "Ein Kaffee, bitte.", level),
        "text_msg": Prompts.text_msg(CONTEXT, level),
    }


class TestNoHardcodedLevelInPrompts(unittest.TestCase):
    def test_template_source_has_no_hardcoded_a2(self):
        with open(os.path.join(ROOT, "prompts", "templates.py"),
                  encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("A2", source)

    def test_every_prompt_uses_requested_level(self):
        for level in ("A1", "B1"):
            for name, prompt in render_all_prompts(level).items():
                with self.subTest(level=level, prompt=name):
                    self.assertIn(level, prompt)
                    self.assertNotIn("A2", prompt)


class TestSheetsDefaultLevel(unittest.TestCase):
    def test_sheets_level_is_configurable_default_level(self):
        from services import sheets as sheets_module

        service = sheets_module.SheetsService()
        # settings is a frozen dataclass: swap the module-level
        # reference instead of mutating the field.
        with patch.object(sheets_module, "settings",
                          SimpleNamespace(default_level="B1")):
            self.assertEqual(service.get_user_level(123), "B1")
        with patch.object(sheets_module, "settings",
                          SimpleNamespace(default_level="bogus")):
            self.assertEqual(service.get_user_level(123), "A1")

    def test_default_level_defaults_to_a1(self):
        from config import settings

        # DEFAULT_LEVEL unset in the test environment.
        if "DEFAULT_LEVEL" not in os.environ:
            self.assertEqual(settings.default_level, "A1")


class TestOracleUnknownLevelFallback(unittest.TestCase):
    def test_unknown_level_falls_back_to_a1_word_list(self):
        self.assertEqual(default_level_context("C2"),
                         default_level_context("A1"))
        self.assertEqual(default_level_context(""),
                         default_level_context("A1"))
        self.assertIn("Parole A1:", default_level_context("unknown"))


if __name__ == "__main__":
    unittest.main()
