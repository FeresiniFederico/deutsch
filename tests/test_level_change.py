"""Tests for the German level change flow.

Progress-card '🎓 Cambia livello' button and /livello command
open an inline CEFR picker (A1-C2, current marked); tapping a
level updates users.level_code, clears ready next exercise/text
(generated at the old level) and refreshes the progress card.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from services import telegram_ux as ux
from handlers.telegram import handle_level_change, register_handlers


class _FakeInlineButton:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class _FakeInlineMarkup:
    def __init__(self):
        self.keyboard = []

    def row(self, *buttons):
        self.keyboard.append(list(buttons))


def _inline_buttons(build):
    with patch.object(ux, "InlineKeyboardButton", _FakeInlineButton), \
            patch.object(ux, "InlineKeyboardMarkup", _FakeInlineMarkup):
        markup = build()
    return [
        (button.text, button.callback_data)
        for row in markup.keyboard for button in row
    ]


class _Storage:
    def __init__(self, level="A2"):
        self.level = level
        self.cleared = []

    def get_user_level(self, chat_id=None):
        return self.level

    def set_user_level(self, chat_id, level):
        self.level = level

    def clear_next_exercise(self, chat_id):
        self.cleared.append("exercise")

    def clear_next_text(self, chat_id):
        self.cleared.append("text")


class TestLevelPicker(unittest.TestCase):
    def test_progress_card_has_change_level_button(self):
        buttons = _inline_buttons(ux.progress_card_buttons)
        self.assertIn(("🎓 Cambia livello", "ux:livello"), buttons)

    def test_picker_marks_current_and_lists_all_levels(self):
        buttons = _inline_buttons(lambda: ux.level_picker_buttons("B1"))
        self.assertEqual(
            [data for _label, data in buttons],
            [f"ux:livello:{level}" for level in ux.CEFR_LEVELS],
        )
        labels = [label for label, _data in buttons]
        self.assertIn("✅ B1", labels)
        self.assertIn("A1", labels)

    def test_send_picker_shows_current(self):
        bot = MagicMock()
        self.assertTrue(ux.send_level_picker(bot, _Storage("A2"), 1))
        text = bot.send_message.call_args.args[1]
        self.assertIn("A2", text)


class TestHandleLevelChange(unittest.TestCase):
    def test_change_updates_clears_and_confirms(self):
        bot, storage = MagicMock(), _Storage("A2")
        with patch("handlers.telegram.update_progress_card") as card:
            self.assertTrue(handle_level_change(
                bot, storage, 1, "b1", message_id=55,
            ))
        self.assertEqual(storage.level, "B1")
        self.assertEqual(storage.cleared, ["exercise", "text"])
        edited = bot.edit_message_text.call_args.args[0]
        self.assertIn("A2 → B1", edited)
        card.assert_called_once()

    def test_same_level_no_write_no_clear(self):
        bot, storage = MagicMock(), _Storage("A2")
        with patch("handlers.telegram.update_progress_card"):
            self.assertTrue(handle_level_change(bot, storage, 1, "A2"))
        self.assertEqual(storage.cleared, [])
        self.assertIn("già al livello A2",
                      bot.send_message.call_args.args[1])

    def test_invalid_level_rejected(self):
        bot, storage = MagicMock(), _Storage("A2")
        self.assertFalse(handle_level_change(bot, storage, 1, "Z9"))
        self.assertFalse(handle_level_change(bot, storage, 1, ""))
        self.assertEqual(storage.level, "A2")
        bot.send_message.assert_not_called()


class TestWiring(unittest.TestCase):
    def _handlers(self, storage):
        bot = MagicMock()
        captured = {"callbacks": []}

        def message_handler(func=None):
            def decorator(fn):
                captured["message"] = fn
                return fn
            return decorator

        def callback_handler(func=None):
            def decorator(fn):
                captured["callbacks"].append((func, fn))
                return fn
            return decorator

        bot.message_handler.side_effect = message_handler
        bot.callback_query_handler.side_effect = callback_handler
        register_handlers(
            bot=bot, storage=storage, gemini=MagicMock(),
            trigger_morning_task_fn=MagicMock(),
        )
        return bot, captured

    def _storage(self):
        storage = MagicMock()
        storage.get_conversation_status.return_value = ""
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

    def _ux_handler(self, captured):
        handlers = [
            fn for func, fn in captured["callbacks"]
            if func(MagicMock(data="ux:livello"))
        ]
        self.assertEqual(len(handlers), 1)
        return handlers[0]

    def test_livello_command_opens_picker(self):
        storage = self._storage()
        _bot, captured = self._handlers(storage)
        with patch("handlers.telegram.send_level_picker") as picker:
            captured["message"](self._message("/livello"))
        picker.assert_called_once()

    def test_callback_opens_picker_and_applies_level(self):
        storage = self._storage()
        _bot, captured = self._handlers(storage)
        handler = self._ux_handler(captured)

        call = MagicMock()
        call.id = "cb1"
        call.data = "ux:livello"
        call.message.chat.id = 123
        call.from_user.id = 123
        with patch("handlers.telegram.send_level_picker") as picker:
            handler(call)
        picker.assert_called_once()

        call.data = "ux:livello:B2"
        call.message.message_id = 9
        with patch("handlers.telegram.update_progress_card"):
            handler(call)
        storage.set_user_level.assert_called_once_with(123, "B2")
        storage.clear_next_exercise.assert_called_once_with(123)
        storage.clear_next_text.assert_called_once_with(123)

    def test_callback_from_other_user_ignored(self):
        storage = self._storage()
        _bot, captured = self._handlers(storage)
        handler = self._ux_handler(captured)
        call = MagicMock()
        call.id = "cb"
        call.data = "ux:livello:C1"
        call.message.chat.id = 123
        call.from_user.id = 999
        handler(call)
        storage.set_user_level.assert_not_called()

    def test_invalid_callback_level_ignored(self):
        storage = self._storage()
        _bot, captured = self._handlers(storage)
        handler = self._ux_handler(captured)
        call = MagicMock()
        call.id = "cb"
        call.data = "ux:livello:XX"
        call.message.chat.id = 123
        call.from_user.id = 123
        handler(call)
        storage.set_user_level.assert_not_called()


class TestOracleSetUserLevel(unittest.TestCase):
    def test_update_sql_and_uppercase(self):
        from services.oracle_storage import OracleStorage

        storage = OracleStorage.__new__(OracleStorage)
        storage._require_chat_id = lambda chat_id: int(chat_id)
        storage.ensure_user = MagicMock()
        storage._write = MagicMock()
        storage.set_user_level(42, "b1")
        sql, params = storage._write.call_args.args
        self.assertIn("UPDATE users SET level_code", sql)
        self.assertEqual(params, {"chat_id": 42, "level_code": "B1"})


if __name__ == "__main__":
    unittest.main()
