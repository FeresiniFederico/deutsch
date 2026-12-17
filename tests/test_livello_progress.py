"""Regression tests: /livello displays, /progress always sends.

/livello displayed nothing in production: exact-string matching
missed "/livello@BotName", conversation mode swallowed the
command as a reply, and picker send failures were silent.
/progress only edited the pinned card in place, so asking again
showed no new message; it must send a fresh status every time
and never pin.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from services import telegram_ux as ux
from handlers.telegram import register_handlers


class _Storage:
    supports_pinned_progress = True

    def __init__(self):
        self.pinned_id = 777
        self.pinned_writes = []

    def get_user_level(self, chat_id=None):
        return "A2"

    def get_streak(self, chat_id=None):
        return 3, 5

    def get_user_tier(self, chat_id=None):
        return "free"

    def get_pinned_progress_message_id(self, chat_id):
        return self.pinned_id

    def set_pinned_progress_message_id(self, chat_id, message_id):
        self.pinned_writes.append(message_id)


class TestSendProgressStatus(unittest.TestCase):
    def test_sends_fresh_message_every_time_never_pins(self):
        bot, storage = MagicMock(), _Storage()
        self.assertTrue(ux.send_progress_status(bot, storage, 1))
        self.assertTrue(ux.send_progress_status(bot, storage, 1))
        self.assertEqual(bot.send_message.call_count, 2)
        text = bot.send_message.call_args.args[1]
        self.assertIn("A2", text)
        self.assertIn("Streak: 3", text)
        bot.pin_chat_message.assert_not_called()
        bot.edit_message_text.assert_not_called()
        self.assertEqual(storage.pinned_writes, [])


class TestLevelPickerFallback(unittest.TestCase):
    def test_picker_failure_falls_back_to_plain_text(self):
        bot = MagicMock()
        bot.send_message.side_effect = [RuntimeError("boom"), MagicMock()]
        storage = MagicMock()
        storage.get_user_level.return_value = "B1"
        self.assertTrue(ux.send_level_picker(bot, storage, 1))
        self.assertEqual(bot.send_message.call_count, 2)
        fallback = bot.send_message.call_args.args[1]
        self.assertIn("B1", fallback)
        self.assertIn("C2", fallback)


class TestWiring(unittest.TestCase):
    def _handlers(self, storage):
        bot = MagicMock()
        captured = {}

        def message_handler(func=None):
            def decorator(fn):
                captured["message"] = fn
                return fn
            return decorator

        def callback_handler(func=None):
            def decorator(fn):
                return fn
            return decorator

        bot.message_handler.side_effect = message_handler
        bot.callback_query_handler.side_effect = callback_handler
        register_handlers(
            bot=bot, storage=storage, gemini=MagicMock(),
            trigger_morning_task_fn=MagicMock(),
        )
        return bot, captured

    def _storage(self, in_conversation=False):
        storage = MagicMock()
        storage.get_conversation_status.return_value = (
            "CONVERSATION" if in_conversation else ""
        )
        storage.is_admin.return_value = False
        storage.get_user_level.return_value = "A2"
        return storage

    def _message(self, text, chat_id=123):
        message = MagicMock()
        message.text = text
        message.chat.id = chat_id
        message.message_id = 1
        message.from_user.id = chat_id
        message.from_user.username = "anna"
        message.from_user.first_name = "Anna"
        return message

    def test_livello_variants_open_picker(self):
        for text in ("/livello", "livello", "/livello@DeutschBot"):
            storage = self._storage()
            _bot, captured = self._handlers(storage)
            with patch("handlers.telegram.send_level_picker") as picker:
                captured["message"](self._message(text))
            picker.assert_called_once_with(_bot, storage, 123)

    def test_livello_escapes_conversation_mode(self):
        storage = self._storage(in_conversation=True)
        _bot, captured = self._handlers(storage)
        with patch("handlers.telegram.send_level_picker") as picker:
            captured["message"](self._message("/livello"))
        picker.assert_called_once()

    def test_progress_sends_status_never_updates_pinned_card(self):
        for text in ("/progress", "progress", "/progress@DeutschBot"):
            storage = self._storage()
            _bot, captured = self._handlers(storage)
            with patch("handlers.telegram.send_progress_status") as send, \
                    patch("handlers.telegram.update_progress_card") as card:
                captured["message"](self._message(text))
                captured["message"](self._message(text))
            self.assertEqual(send.call_count, 2)
            card.assert_not_called()

    def test_progress_escapes_conversation_mode(self):
        storage = self._storage(in_conversation=True)
        _bot, captured = self._handlers(storage)
        with patch("handlers.telegram.send_progress_status") as send:
            captured["message"](self._message("/progress"))
        send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
