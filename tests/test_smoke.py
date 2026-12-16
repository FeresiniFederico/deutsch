"""
Unit and smoke tests for the refactored bot modules.
"""

import os
import sys

# Make the repository root importable, then install the shared test
# stubs (see tests/stubs.py) before importing any production module.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
import tempfile
import py_compile
from unittest.mock import MagicMock, patch


from prompts import Prompts
from state import get_last_run_date, save_last_run_date
from handlers.telegram import send_long_message


class TestBotModules(unittest.TestCase):
    def test_py_compile_all_files(self):
        """Verify that all python source files compile without syntax errors."""
        files = [
            "config.py",
            "state.py",
            "prompts/__init__.py",
            "prompts/templates.py",
            "services/__init__.py",
            "services/access.py",
            "services/payment.py",
            "services/storage.py",
            "services/sheets.py",
            "services/gemini.py",
            "services/tts.py",
            "services/pdf_guide.py",
            "tests/stubs.py",
            "tests/conftest.py",
            "tests/test_stubs.py",
            "handlers/__init__.py",
            "handlers/telegram.py",
            "bot.py",
        ]
        for f in files:
            with self.subTest(file=f):
                py_compile.compile(f, doraise=True)

    def test_prompts_generation(self):
        """Verify prompt templates generation and marker inclusion."""
        context = "Vocabolario A2: il cane, il gatto"
        standard_prompt = Prompts.daily_exercise(context=context, is_friday=False)
        # The daily prompt was rewritten (historical-inspiration version);
        # assert on its current stable wording, not the old phrase.
        self.assertIn("Write a short, coherent paragraph in Italian", standard_prompt)
        self.assertIn(context, standard_prompt)
        self.assertNotIn(Prompts.MARKER_SUMMARY, standard_prompt)

        friday_prompt = Prompts.daily_exercise(context=context, is_friday=True)
        self.assertIn(Prompts.MARKER_SUMMARY, friday_prompt)
        # The Friday expansion was rewritten too: it now asks for a
        # context update after the marker instead of the old wording.
        self.assertIn("Context Update Requirement", friday_prompt)

        flashcards_prompt = Prompts.flashcards(context=context)
        # Structured JSON now; spoilers revealed all at once.
        self.assertIn('"cards"', flashcards_prompt)
        self.assertNotIn("<tg-spoiler>", flashcards_prompt)

        audio_prompt = Prompts.audio_translation(context=context)
        self.assertIn("Translate the Italian text contained in the context above into German", audio_prompt)

        corr_prompt = Prompts.exercise_correction(exercise_context="Frase 1", student_answer="Mia risposta")
        # The correction prompt is now in Italian, not English.
        self.assertIn("Sei un insegnante di tedesco", corr_prompt)
        self.assertIn("Mia risposta", corr_prompt)

    def test_send_long_message_chunking(self):
        """Verify message chunking respects newline boundaries."""
        mock_bot = MagicMock()
        short_text = "Hello world"
        send_long_message(mock_bot, 12345, short_text, max_len=50)
        mock_bot.send_message.assert_called_once_with(12345, short_text)

        mock_bot.reset_mock()
        # Build 120 char text with newline in middle
        part1 = "Line one with text."
        part2 = "Line two with more text to overflow."
        long_text = f"{part1}\n{part2}"
        send_long_message(mock_bot, 12345, long_text, max_len=30)
        self.assertGreater(mock_bot.send_message.call_count, 1)

    def test_state_management(self):
        """Verify reading and saving last run date through storage."""
        class FakeStorage:
            """Minimal storage stub for the state logic."""
            def __init__(self):
                self._streak = (0, 0)
                self._last_run_date = None

            def get_streak(self):
                return self._streak

            def update_streak(self, streak, max_streak):
                self._streak = (streak, max_streak)

            def get_last_run_date(self):
                return self._last_run_date

            def update_last_run_date(self, date_str):
                self._last_run_date = date_str

        storage = FakeStorage()
        save_last_run_date(storage, "2026-11-15")
        read_date = get_last_run_date(storage)
        self.assertEqual(read_date, "2026-11-15")


if __name__ == "__main__":
    unittest.main()
