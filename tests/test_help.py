"""
Tests for the '?' help command in handlers.telegram.
"""

import os
import sys

# Make the repository root importable, then install the shared test
# stubs (see tests/stubs.py) before importing any production module.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock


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
        self.assertIn("traduzione", args[0][1])
        self.assertNotIn("ancora", args[0][1])
        self.assertIn("flashcards", args[0][1])


if __name__ == "__main__":
    unittest.main()
