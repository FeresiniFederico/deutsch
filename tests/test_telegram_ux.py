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
        self.assertIn("lezioni", names)
        self.assertIn("parola", names)
        self.assertNotIn("lezione", names)
        self.assertNotIn("lesson", names)
        self.assertIn("progress", names)
        self.assertNotIn("logs", names)
        self.assertNotIn("warnings", names)
        for command, description in ux.PUBLIC_COMMANDS:
            self.assertRegex(command, r"^[a-z0-9_]{1,32}$")
            self.assertTrue(1 <= len(description) <= 256)

    def test_admin_commands_add_logs(self):
        names = [c for c, _d in ux.ADMIN_COMMANDS]
        self.assertIn("logs", names)
        self.assertIn("warnings", names)
        self.assertEqual(names[:-2], [c for c, _d in ux.PUBLIC_COMMANDS])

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
    def test_legacy_home_labels_still_map(self):
        # Home labels + legacy Audio/Streak/Stop keep working.
        for label, command in ux._LEGACY_HOME_LABELS.items():
            self.assertEqual(ux.canonical_input(label), command)
        self.assertIsNone(ux.canonical_input("Ich bin müde."))
        self.assertEqual(ux.canonical_input("⏹ Stop"), "stop")
        self.assertEqual(ux.canonical_input("🔥 Streak"), "streak")
        for lvl in ("A1", "A2", "B1", "B2", "C1", "C2"):
            self.assertEqual(
                ux.canonical_input(f"🎓 {lvl}"), "livello")

    def test_mode_exit_labels_map(self):
        self.assertEqual(
            ux.canonical_input("Traduco dopo"), "traduzione_exit")
        self.assertEqual(
            ux.canonical_input("Chiudi lezioni"), "lezioni_exit")
        # Inside conversation they are ordinary replies.
        self.assertIsNone(ux.canonical_input(
            "Traduco dopo", in_conversation=True))

    def test_conversation_labels_only_stop_hint(self):
        self.assertEqual(
            ux.canonical_input("💡 Aiuto", in_conversation=True), "hint",
        )
        self.assertEqual(
            ux.canonical_input("⏹ Stop", in_conversation=True), "stop",
        )
        self.assertEqual(
            ux.canonical_input(
                "⏹ Chiudi conversazione", in_conversation=True),
            "stop",
        )
        self.assertIsNone(
            ux.canonical_input("📚 Lezioni", in_conversation=True),
        )

    def test_mode_keyboards_labels_and_serialize(self):
        # Fake mimics pyTelegramBotAPI row()/to_json (regression:
        # raw KeyboardButton objects are not JSON serializable).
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
            cases = [
                (ux.conversation_keyboard(),
                 ["⏹ Chiudi conversazione", "💡 Aiuto", "🐢 Più lento"]),
                (ux.traduzione_keyboard(), ["Nuovo esercizio", "Traduco dopo"]),
                (ux.lezioni_keyboard(), ["Chiudi lezioni"]),
                (ux.umlaut_keyboard(), ["ä", "ö", "ü", "ß",
                                         "Ä", "Ö", "Ü"]),
            ]
            for markup, expected in cases:
                parsed = json.loads(markup.to_json())
                labels = [
                    b["text"]
                    for row in parsed["keyboard"] for b in row
                ]
                self.assertEqual(labels, expected)
            # Idle = 8 pinned home buttons (actual level);
            # modes show only theirs. Never removed.
            self.assertEqual(
                _keyboard_labels(ux.keyboard_for_status("", "A2")),
                ["📚 Lezioni", "🎓 A2", "✏️ Traduzione", "💬 Conversazione", "📖 Contesto", "✨ Parola", "🃏 Flashcards", "❓ Aiuto"])
            self.assertEqual(
                _keyboard_labels(ux.home_keyboard("B1")),
                ["📚 Lezioni", "🎓 B1", "✏️ Traduzione",
                 "💬 Conversazione", "📖 Contesto", "✨ Parola",
                 "🃏 Flashcards", "❓ Aiuto"])
            self.assertEqual(
                _keyboard_labels(ux.keyboard_for_status("TRADUZIONE")),
                ["Nuovo esercizio", "Traduco dopo"])
            self.assertEqual(
                _keyboard_labels(ux.keyboard_for_status("LEZIONI")),
                ["Chiudi lezioni"])
            self.assertEqual(
                _keyboard_labels(
                    ux.keyboard_for_status("CONVERSATION")),
                ["⏹ Chiudi conversazione", "💡 Aiuto", "🐢 Più lento"])


    def test_comincia_traduzione_markup_callback(self):
        class FakeButton:
            def __init__(self, text, callback_data=None):
                self.text = text
                self.callback_data = callback_data

        class FakeMarkup:
            def __init__(self):
                self.rows = []

            def row(self, *buttons):
                self.rows.append(list(buttons))

        with patch.object(ux, "InlineKeyboardButton", FakeButton), \
                patch.object(ux, "InlineKeyboardMarkup", FakeMarkup):
            markup = ux.comincia_traduzione_markup()
        self.assertEqual(len(markup.rows), 1)
        self.assertIn("Comincia traduzione", markup.rows[0][0].text)
        self.assertEqual(
            markup.rows[0][0].callback_data, "ux:traduzione")


class TestWelcome(unittest.TestCase):
    def _storage(self, level="A2", streak=5):
        storage = MagicMock()
        storage.get_user_level.return_value = level
        storage.get_streak.return_value = (streak, 9)
        return storage

    def test_new_user_welcome_preview_buttons_home_keyboard(self):
        bot = MagicMock()
        with patch.object(ux, "home_keyboard",
                          return_value="HOME_KB") as home:
            self.assertTrue(ux.send_welcome(
                bot, self._storage(level="A1"), 42, created=True))
        home.assert_called_once_with("A1")
        args, kwargs = bot.send_message.call_args_list[0]
        text = args[1]
        self.assertIn("Benvenuto", text)
        self.assertIn(ux.WEBSITE_URL, text)
        self.assertIn("Scegli il livello", text)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        preview = kwargs["link_preview_options"]
        preview_dict = preview.to_dict() if hasattr(preview, "to_dict") else None
        if isinstance(preview_dict, dict):
            self.assertEqual(preview_dict, {
                "is_disabled": False,
                "url": ux.WEBSITE_URL,
                "prefer_large_media": True,
                "show_above_text": True,
            })
        markup = kwargs["reply_markup"]
        markup_dict = markup.to_dict() if hasattr(markup, "to_dict") else None
        if isinstance(markup_dict, dict):
            buttons = [
                b for row in markup_dict["inline_keyboard"]
                for b in row
            ]
            callbacks = [b.get("callback_data") for b in buttons]
            self.assertIn("ux:lezioni", callbacks)
            self.assertIn("ux:traduzione", callbacks)
            self.assertIn("ux:conversation", callbacks)
            self.assertIn("ux:livello", callbacks)
            self.assertIn(
                ux.WEBSITE_URL, [b.get("url") for b in buttons])
        # Second (last) message carries the 8 home buttons.
        args2, kwargs2 = bot.send_message.call_args_list[1]
        self.assertIn("pulsanti qui sotto", args2[1])
        self.assertEqual(kwargs2["reply_markup"], "HOME_KB")

    def test_returning_user_level_and_streak(self):
        bot = MagicMock()
        ux.send_welcome(bot, self._storage(), 42, created=False)
        text = bot.send_message.call_args_list[0].args[1]
        self.assertIn("Bentornato", text)
        self.assertIn("A2", text)
        self.assertIn("streak di 5 giorni", text)

    def test_welcome_failure_falls_back_plain(self):
        bot = MagicMock()
        bot.reply_to.side_effect = RuntimeError("preview rejected")
        message = MagicMock()
        ux.send_welcome(
            bot, self._storage(), 42, created=True, message=message)
        # Plain fallback + keyboard-removal message still sent.
        self.assertEqual(bot.send_message.call_count, 2)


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
            ux.parse_start_payload("/start lezioni_a2-perfekt").kind,
            "lezioni",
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
        self.assertEqual(
            ux.parse_start_payload("/start website").kind, "website",
        )

    def test_old_lesson_deep_link_is_unknown(self):
        self.assertEqual(
            ux.parse_start_payload("/start lesson_a2-perfekt").kind,
            "unknown",
        )

    def test_parse_invalid_payloads(self):
        self.assertEqual(
            ux.parse_start_payload("/start bad.payload!").kind, "invalid",
        )
        self.assertEqual(
            ux.parse_start_payload("/start " + "a" * 65).kind, "invalid",
        )
        self.assertEqual(
            ux.parse_start_payload("/start lezioni_").kind, "unknown",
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
        # Edit + re-pin the SAME message: no fresh card sent.
        self.assertEqual(bot.send_message.call_count, 1)
        self.assertEqual(bot.pin_chat_message.call_count, 2)
        self.assertEqual(
            bot.pin_chat_message.call_args.args[1], 99)

    def test_deleted_card_recreated(self):
        bot = MagicMock()
        bot.send_message.return_value.message_id = 100
        bot.edit_message_text.side_effect = RuntimeError("not found")
        storage = _FakeStorage()
        storage.pinned[1] = 55
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        self.assertEqual(storage.pinned[1], 100)
        bot.pin_chat_message.assert_called_once_with(
            1, 100, disable_notification=True)
        bot.unpin_chat_message.assert_called_once_with(1, 55)

    def test_restore_existing_card_sends_no_fresh_message(self):
        # PR #64 report: exiting a mode sent a new "progressi"
        # message. Restore must edit + re-pin in place only.
        bot = MagicMock()
        storage = _FakeStorage()
        storage.pinned[1] = 55
        self.assertTrue(ux.restore_progress_card(bot, storage, 1))
        bot.send_message.assert_not_called()
        bot.edit_message_text.assert_called_once()
        bot.pin_chat_message.assert_called_once_with(
            1, 55, disable_notification=True)
        bot.unpin_chat_message.assert_not_called()

    def test_unchanged_card_is_success(self):
        bot = MagicMock()
        bot.edit_message_text.side_effect = RuntimeError(
            "Bad Request: message is not modified",
        )
        storage = _FakeStorage()
        storage.pinned[1] = 55
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.send_message.assert_not_called()
        # Unchanged but possibly unpinned: re-pin same id.
        bot.pin_chat_message.assert_called_once_with(
            1, 55, disable_notification=True)

    def test_no_pinned_support_unpinned(self):
        bot = MagicMock()
        bot.send_message.return_value.message_id = 7
        storage = _FakeStorage()
        storage.supports_pinned_progress = False
        self.assertTrue(ux.update_progress_card(bot, storage, 1))
        bot.pin_chat_message.assert_not_called()
        self.assertEqual(storage.pinned, {})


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
        with patch("handlers.telegram.send_lesson_list") as lesson:
            captured["message"](self._message("📚 Lezioni"))
        lesson.assert_called_once()

    def test_lezioni_and_progress_commands(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.send_lesson_list") as lesson, \
                patch("handlers.telegram.send_progress_status") as status, \
                patch("handlers.telegram.update_progress_card") as card:
            captured["message"](self._message("/lezioni"))
            captured["message"](self._message("/progress"))
        lesson.assert_called_once()
        # /progress sends a fresh status message; it never
        # pins or edits the pinned progress card.
        status.assert_called_once()
        card.assert_not_called()

    def test_start_deep_link_lezioni_and_claim(self):
        bot, captured, _storage, _trigger = self._handlers()
        with patch("handlers.telegram.send_lesson_list") as lesson, \
                patch("handlers.telegram.update_progress_card"):
            captured["message"](self._message("/start lezioni_a2_perfekt"))
            captured["message"](self._message("/start claim_secret123"))
        lesson.assert_called_once()
        sent = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("attivazione" in t for t in sent))

    def test_start_website_deep_link_starts_first_exercise(self):
        bot, captured, _storage, trigger = self._handlers()
        with patch("handlers.telegram.update_progress_card"), \
                patch("handlers.telegram.threading.Thread") as thread:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args),
            )
            captured["message"](self._message("/start website"))
        trigger.assert_called_once()
        sent = [c.args[1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("primo esercizio" in t for t in sent))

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
            captured["message"](self._message("📚 Lezioni"))
        hint.assert_called_once()
        reply.assert_called_once()

    def test_ux_callback_routes_actions(self):
        bot, captured, _storage, trigger = self._handlers()
        ux_handlers = [
            fn for func, fn in captured["callbacks"]
            if func(MagicMock(data="ux:context"))
        ]
        self.assertEqual(len(ux_handlers), 1)
        call = MagicMock()
        call.id = "cb"
        call.data = "ux:context"
        call.message.chat.id = 123
        with patch("handlers.telegram.send_context") as context:
            ux_handlers[0](call)
        context.assert_called_once()
        bot.answer_callback_query.assert_called_once()


    def test_progress_buttons_have_context_not_quiz(self):
        from services import telegram_ux as ux

        class FakeButton:
            def __init__(self, text, callback_data=None):
                self.text = text
                self.callback_data = callback_data

        class FakeMarkup:
            def __init__(self):
                self.keyboard = []

            def row(self, *buttons):
                self.keyboard.append(list(buttons))

        with patch.object(ux, "InlineKeyboardButton", FakeButton), \
                patch.object(ux, "InlineKeyboardMarkup", FakeMarkup):
            markup = ux.progress_card_buttons()
        buttons = [b for row in markup.keyboard for b in row]
        labels = [b.text for b in buttons]
        callbacks = [b.callback_data for b in buttons]
        self.assertIn("📖 Contesto", labels)
        self.assertIn("ux:context", callbacks)
        self.assertNotIn("🎯 Quiz", labels)
        self.assertNotIn("ux:quiz", callbacks)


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
