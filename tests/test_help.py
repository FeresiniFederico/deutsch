"""
Tests for the '?' help command in handlers.telegram.
"""
import sys
import unittest
from unittest.mock import MagicMock

# Provide mock stubs for external libraries if not installed in current environment
for mod in ["telebot", "telebot.types", "gspread", "google", "google.genai", "gtts", "apscheduler", "apscheduler.schedulers", "apscheduler.schedulers.background"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

from handlers.telegram import SUPPORTED_INPUTS, format_supported_inputs, handle_help_command


class TestHelpCommand(unittest.TestCase):
    def test_help_lists_every_supported_command(self):
        help_text = format_supported_inputs()
        for cmd, _description in SUPPORTED_INPUTS:
            with self.subTest(cmd=cmd):
                self.assertIn(cmd, help_text)

    def test_help_mentions_solution_fallback(self):
        help_text = format_supported_inputs()
        self.assertIn("soluzione", help_text)

    def test_handle_help_command_sends_list_to_sender_chat(self):
        mock_bot = MagicMock()
        handle_help_command(mock_bot, 12345)
        mock_bot.send_message.assert_called_once()
        args = mock_bot.send_message.call_args
        self.assertEqual(args[0][0], 12345)
        self.assertIn("ancora", args[0][1])
        self.assertIn("flashcards", args[0][1])


if __name__ == "__main__":
    unittest.main()
