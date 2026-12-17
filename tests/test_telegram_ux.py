"""Tests for the cheap Telegram UX wins (services/telegram_ux.py
plus wiring in handlers/telegram.py, handlers/conversation.py,
handlers/demo_quiz.py and bot.py startup/morning send).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import json
import unittest
from unittest.mock import MagicMock, patch

from services import telegram_ux as ux
from services.telegram_webhook import ALLOWED_UPDATES


def _keyboard_labels(markup):
    labels = []
    for row in getattr(markup, "keyboard", []) or []:
        for button in row:
            if isinstance(button, dict):
                labels.append(button.get("text"))
            else:
                labels.append(getattr(button, "text", button))
    return labels


class TestCommandMenu(unittest.TestCase):
    def test_public_commands_valid_and_italian(self):
        names = [c for c, _d in ux.PUBLIC_COMMANDS]
        self.assertIn("lezione", names)
        self.assertIn("progress", names)
        self.assertNotIn("logs", names)
        for command, description in ux.PUBLIC_COMMANDS:
            self.assertRegex(command, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(description) <= 256)

    def test_admin_commands_add_logs(self):
        names = [c for c, _d in ux.ADMIN_COMMANDS]
        self.assertIn("logs", names)
        self.assertEqual(names[:-1], [c for c, _d in ux.PUBLIC_COMMANDS])

    def test_setup_registers_scopes_language_admin_and_menu(self):
        bot = MagicMock()

        class FakeBotCommand:
            def __init__(self, command, description):
                self.command = command
                self.description = description

        with patch.object(ux, "BotCommand", FakeBotCommand):
            self.assertTrue(ux.setup_bot_commands(bot, admin_chat_ids=[42]))
        # default + all_private_chats + admin chat, each with and
        # without language_code="it".
        self.assertEqual(bot.set_my_commands.call_count, 6)
        languages = {
            call.kwargs.get("language_code")
            for call in bot.set_my_commands.call_args_list
        }
        self.assertEqual(languages, {None, "it"})
        admin_lists = [
            call.args[0] for call in bot.set_my_commands.call_args_list
            if any(
                getattr(cmd, "command", None) == "logs"
                for cmd in call.args[0]
            )
        ]
        self.assertEqual(len(admin_lists), 2)  # admin scope, 2 languages
        bot.set_chat_menu_button.assert_called_once()

    def test_setup_failure_is_best_effort(self):
        bot = MagicMock()
        bot.set_my_commands.side_effect = RuntimeError("api down")
        bot.set_chat_menu_button.side_effect = RuntimeError("api down")
        self.assertFalse(ux.setup_bot_commands(bot, admin_chat_ids=[1]))


class TestKeyboards(unittest.TestCase):
    def test_home_labels_map_to_commands(self):
        for label, command in ux.HOME_BUTTONS:
            self.assertEqual(ux.canonical_input(label), command)
        self.assertIsNone(ux.canonical_input("Ich bin müde."))
        self.assertEqual(ux.canonical_input("⏹ Stop"), "stop")

    def test_conversation_labels_only_stop_hint(self):
        self.assertEqual(
            ux.canonical_input("💡 Aiuto", in_conversation=True), "hint",
        )
        self.assertEqual(
            ux.canonical_input("⏹ Stop", in_conversation=True), "stop",
        )
        # Home labels are conversation replies inside the mode.
        self.assertIsNone(
            ux.canonical_input("📚 Lezione", in_conversation=True),
        )

    def test_keyboards_carry_labels_and_serialize(self):
        # Fake mimics pyTelegramBotAPI: row() converts buttons to
        # plain dicts, and to_json() is json.dumps of the markup.
        # Regression: _reply_keyboard used to overwrite
        # markup.keyboard with raw KeyboardButton objects, so
        # every reply keyboard raised "KeyboardButton is not
        # JSON serializable" in production (2026-12-17).
        class FakeButton:
            def __init__(self, text):
                self.text = text

        class FakeMarkup:
            def __init__(self, **kwargs):
                self.keyboard = []
                self.kwargs = kwargs

            def row(self, *buttons):
                self.keyboard.append(
                    [{"text": b.text} for b in buttons])

            def to_json(self):
                return json.dumps({"keyboard": self.keyboard})

        with patch.object(ux, "KeyboardButton", FakeButton), \
                patch.object(ux, "ReplyKeyboardMarkup", FakeMarkup):
            for markup, expected in [
                (ux.home_keyboard(), "📚 Lezione"),
                (ux.conversation_keyboard(), "⏹ Stop"),
                (ux.umlaut_keyboard(), "ß"),
            ]:
                parsed = json.loads(markup.to_json())
                labels = [
                    b["text"]
                    for row in parsed["keyboard"] for b in row
                ]
                self.assertIn(expected, labels)
            self.assertEqual(
                _keyboard_labels(ux.conversation_keyboard()),
                ["⏹ Stop", "💡 Aiuto"],
            )


class TestActionsReactionsEffects(unittest.TestCase):
    def test_chat_action_best_effort(self):
        bot = MagicMock()
        self.assertTrue(ux.send_chat_action(bot, 1, "typing"))
        bot.send_chat_action.assert_called_once_with(1, "typing")
        bot.send_chat_action.side_effect = RuntimeError("nope")
        self.assertFalse(ux.send_chat_action(bot, 1, "typing"))

    def test_reaction_best_effort_and_no_new_update_kind(self):
        bot = MagicMock()
        self.assertTrue(ux.react(bot, 1, 7, "✅"))
        bot.set_message_reaction.assert_called_once()
        self.assertFalse(ux.react(bot, 1, None, "✅"))
        bot.set_message_reaction.side_effect = RuntimeError("nope")
        self.assertFalse(ux.react(bot, 1, 7, "✅"))
        # Sending reactions needs no message_reaction updates:
        # webhook registration is unchanged, no re-register.
        self.assertEqual(ALLOWED_UPDATES, ["message", "callback_query"])

    def test_milestone_effect_config_gated_with_fallback(self):
        bot = MagicMock()
        self.assertTrue(ux.send_milestone(bot, 1, "🎉"))
        bot.send_message.assert_called_once_with(1, "🎉")

        bot = MagicMock()
        bot.send_message.side_effect = [RuntimeError("bad effect"), None]
        self.assertTrue(
            ux.send_milestone(bot, 1, "🎉", effect_id="some-effect"),
        )
        self.assertEqual(bot.send_message.call_count, 2)
        self.assertEqual(
            bot.send_message.call_args_list[0].kwargs["message_effect_id"],
            "some-effect",
        )
        self.assertNotIn(
            "message_effect_id", bot.send_message.call_args_list[1].kwargs,
        )


class TestDeepLinks(unittest.TestCase):
    def test_parse_kinds(self):
        self.assertIsNone(ux.parse_start_payload("/start"))
        self.assertEqual(
            ux.parse_start_payload("/start lesson_a2-perfekt").kind,
            "lesson",
        )
        self.assertEqual(
            ux.parse_start_payload("/start ref_abc123").value, "abc123",
        )
        self.assertEqual(
            ux.parse_start_payload("/start claim_xyz").kind, "claim",
        )
        self.assertEqual(
            ux.parse_start_payload("/start whatever").kind, "unknown",
        )

    def test_parse_invalid_payloads(self):
        self.assertEqual(
            ux.parse_start_payload("/start bad.payload!").kind, "invalid",
        )
        self.assertEqual(
            ux.parse_start_payload("/start " + "a" * 65).kind, "invalid",
        )
        self.assertEqual(
            ux.parse_start_payload("/start lesson_").kind, "unknown",
        )


class _FakeStorage:
    supports_pinned_progress = True

    def __init__(self):
        self.pinned = {}
        self.level = "A2"
        self.streak = (3, 5)
        self.tier = "free"

    def get_user_level(self, chat_id=None):
        return self.level

    def get_streak(self, chat_id=None):
        return self.streak

    def get_user_tier(self, chat_id):
        return self.tier

    def get_pinned_progress_message_id(self, chat_id):
        return self.pinned.get(chat_id)

    def set_pinned_progress_message_id(self, chat_id, message_id):
        self.pinned[chat_id] = message_id


class TestProgressCard(unittest.TestCase):
    def setUp(self):
        ux._progress_card_cache.clear()

    def test_format_card(self):
        text = ux.format_progress_card("A2", 3, 5, "free")
        self.assertIn("A2", text)
        self.assertIn("3 giorni", text)
        self.assertIn("gratuito", text)

    def test_create_pin_store_then_edit_in_place(self):
        bot = MagicMock()
        bot.send_message.return_value.message_id = 99
        storage = _FakeStorage()
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.pin_chat_message.assert_called_once()
        self.assertEqual(storage.pinned[1], 99)

        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.edit_message_text.assert_called_once()
        self.assertEqual(bot.edit_message_text.call_args.args[2], 99)
        self.assertEqual(bot.send_message.call_count, 1)

    def test_deleted_card_recreated(self):
        bot = MagicMock()
        bot.send_message.return_value.message_id = 100
        bot.edit_message_text.side_effect = RuntimeError("not found")
        storage = _FakeStorage()
        storage.pinned[1] = 55
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        self.assertEqual(storage.pinned[1], 100)

    def test_unchanged_card_is_success(self):
        bot = MagicMock()
        bot.edit_message_text.side_effect = RuntimeError(
            "Bad Request: message is not modified",
        )
        storage = _FakeStorage()
        storage.pinned[1] = 55
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.send_message.assert_not_called()

    def test_no_pinned_support_unpinned(self):
        bot = MagicMock()
        bot.send_message.return_value.message_id = 7
        storage = _FakeStorage()
        storage.supports_pinned_progress = False
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.pin_chat_message.assert_not_called()
        self.assertEqual(storage.pinned, {})


class TestLessonCard(unittest.TestCase):
    def test_rich_card_sent(self):
        bot = MagicMock()
        self.assertTrue(ux.send_lesson_card(bot, 1))
        args, kwargs = bot.send_message.call_args
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIn("blockquote expandable", args[1])
        self.assertIn("reply_markup", kwargs)

    def test_plain_fallback_when_rich_rejected(self):
        bot = MagicMock()
        bot.send_message.side_effect = [RuntimeError("bad html"), None]
        self.assertTrue(ux.send_lesson_card(bot, 1))
        self.assertEqual(bot.send_message.call_count, 2)
        self.assertNotIn(
            "parse_mode", bot.send_message.call_args_list[1].kwargs,
        )


class TestWiring(unittest.TestCase):
    def _handlers(self, storage=None):
        from handlers.telegram import register_handlers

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
        if storage is None:
            storage = MagicMock()
            storage.get_conversation_status.return_value = ""
            storage.is_admin.return_value = False
        trigger = MagicMock()
        register_handlers(
            bot=bot, storage=storage, gemini=MagicMock(),
            trigger_morning_task_fn=trigger,
        )
        return bot, captured, storage, trigger

    def _message(self, text, chat_id=123):
        message = MagicMock()
        message.text = text
        message.chat.id = chat_id
        message.message_id = 1
        message.from_user.username = "anna"
        message.from_user.first_name = "Anna"
        return message

    def test_home_label_routes_to_lesson(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.send_lesson_card") as lesson:
            captured["message"](self._message("📚 Lezione"))
        lesson.assert_called_once()

    def test_lezione_and_progress_commands(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.send_lesson_card") as lesson, \
                patch("handlers.telegram.send_progress_status") as status, \
                patch("handlers.telegram.update_progress_card") as card:
            captured["message"](self._message("/lezione"))
            captured["message"](self._message("/progress"))
        lesson.assert_called_once()
        # /progress sends a fresh status message; it never
        # pins or edits the pinned progress card.
        status.assert_called_once()
        card.assert_not_called()

    def test_start_deep_link_lesson_and_claim(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.send_lesson_card") as lesson, \
                patch("handlers.telegram.update_progress_card"):
            captured["message"](self._message("/start lesson_a2_perfekt"))
            captured["message"](self._message("/start claim_secret123"))
        lesson.assert_called_once()
        sent = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("attivazione" in t for t in sent))

    def test_start_invalid_deep_link_still_welcomes(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.update_progress_card"):
            captured["message"](self._message("/start bad.payload!"))
        bot.reply_to.assert_called()
        sent = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("non è valido" in t for t in sent))

    def test_conversation_hint_and_home_label_is_reply(self):
        storage = MagicMock()
        storage.get_conversation_status.return_value = "CONVERSATION"
        storage.is_admin.return_value = False
        bot, captured, _s, _t = self._handlers(storage)
        with patch(
            "handlers.telegram.handle_conversation_hint",
        ) as hint, patch(
            "handlers.telegram.handle_conversation_reply",
        ) as reply, patch("handlers.telegram.threading.Thread") as thread:
            # Run thread targets inline for the reply assertion.
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args),
            )
            captured["message"](self._message("💡 Aiuto"))
            captured["message"](self._message("📚 Lezione"))
        hint.assert_called_once()
        reply.assert_called_once()

    def test_ux_callback_routes_actions(self):
        bot, captured, _storage, trigger = self._handlers()
        ux_handlers = [
            fn for func, fn in captured["callbacks"]
            if func(MagicMock(data="ux:quiz"))
        ]
        self.assertEqual(len(ux_handlers), 1)
        call = MagicMock()
        call.id = "cb"
        call.data = "ux:quiz"
        call.message.chat.id = 123
        with patch("handlers.telegram.start_demo_quiz") as quiz:
            ux_handlers[0](call)
        quiz.assert_called_once()
        bot.answer_callback_query.assert_called_once()


class TestConversationHint(unittest.TestCase):
    def test_hint_reveals_last_assistant_sentence(self):
        from handlers.conversation import handle_conversation_hint

        bot = MagicMock()
        storage = MagicMock()
        storage.get_conversation_history.return_value = [
            {"role": "assistant", "text": "Was darf es sein?",
             "text_it": "Cosa desidera?"},
            {"role": "user", "text": "Ein Kaffee"},
        ]
        handle_conversation_hint(bot, 1, storage)
        text = bot.send_message.call_args.args[1]
        self.assertIn("Was darf es sein?", text)
        self.assertIn("Cosa desidera?", text)


if __name__ == "__main__":
    unittest.main()
