"""Mode status + keyboard redesign.

Traduzione/lezioni/conversation are DB modes (users.status);
each shows only its exit reply keyboard. Idle (empty status)
shows the 8 pinned home buttons; exit restores them last.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from services.storage import (
    CONVERSATION_STATUS,
    LEZIONI_STATUS,
    TRADUZIONE_STATUS,
)


class FakeStorage:
    """One status string, like the Oracle users row."""

    supports_pinned_progress = False

    def __init__(self, status=""):
        self.status = status
        self.history = []
        self.abandoned = 0
        self.registered = []
        self.wizard = None
        self.lesson_session = None

    def ensure_user(self, chat_id, username=None, first_name=None):
        self.registered.append(chat_id)
        return False

    def get_user_tier(self, chat_id):
        return "free"

    def get_user_status(self, chat_id):
        return self.status

    def set_user_status(self, chat_id, status):
        self.status = status

    def get_conversation_status(self, chat_id):
        return CONVERSATION_STATUS if self.status == CONVERSATION_STATUS else ""

    def set_conversation_status(self, chat_id, status):
        self.status = status

    def get_conversation_history(self, chat_id):
        return list(self.history)

    def set_conversation_history(self, chat_id, messages):
        self.history = list(messages)

    def get_active_lesson_session(self, chat_id):
        return self.lesson_session

    def get_lesson_session(self, chat_id, session_id):
        return self.lesson_session

    def get_personal_word_wizard(self, chat_id):
        return self.wizard

    def clear_personal_word_wizard(self, chat_id):
        self.wizard = None
        return True

    def abandon_lesson_sessions(self, chat_id):
        self.abandoned += 1

    def get_user_level(self, chat_id):
        return "A2"

    def get_streak(self, chat_id=None):
        return (3, 5)

    def is_admin(self, chat_id):
        return False

    exercise = ""

    def get_exercise(self, chat_id=None):
        return self.exercise

    def update_exercise(self, text, chat_id=None):
        self.exercise = text

    def clear_current_exercise(self, chat_id=None):
        self.exercise = ""


def _handlers(storage):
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
    trigger = MagicMock()
    register_handlers(
        bot=bot, storage=storage, gemini=MagicMock(),
        trigger_morning_task_fn=trigger,
    )
    return bot, captured, trigger


def _message(text, chat_id=123):
    message = MagicMock()
    message.text = text
    message.chat.id = chat_id
    message.message_id = 1
    message.from_user.username = "anna"
    message.from_user.first_name = "Anna"
    return message


def _labels(markup):
    labels = []
    for row in getattr(markup, "keyboard", []) or []:
        for button in row:
            labels.append(
                button.get("text") if isinstance(button, dict)
                else getattr(button, "text", button))
    return labels


def _sent_markups(bot):
    return [
        c.kwargs.get("reply_markup")
        for c in bot.send_message.call_args_list
    ]


class TestTraduzioneMode(unittest.TestCase):
    def test_enter_then_traduco_dopo_exits_to_idle(self):
        storage = FakeStorage()
        bot, captured, trigger = _handlers(storage)
        with patch("handlers.telegram.threading.Thread") as thread, \
                patch("handlers.telegram.traduzione_keyboard",
                      return_value="TRADUZIONE_KB"):
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message("traduzione"))
        self.assertEqual(storage.status, TRADUZIONE_STATUS)
        trigger.assert_called_once()
        self.assertIn("TRADUZIONE_KB", _sent_markups(bot))

        bot.reset_mock()
        with patch("handlers.telegram.restore_progress_card") as card, \
                patch("handlers.telegram.home_keyboard",
                      return_value="HOME_KB") as home:
            captured["message"](_message("Traduco dopo"))
        self.assertEqual(storage.status, "")
        card.assert_called_once()
        # Exit message (last) carries the 8 home buttons,
        # level button showing the actual level.
        home.assert_called_once_with("A2")
        self.assertEqual(_sent_markups(bot)[-1], "HOME_KB")

    def test_solution_still_corrected_in_mode(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        storage.exercise = "Traduci: vado a casa."
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.handle_student_solution") as solve, \
                patch("handlers.telegram.threading.Thread") as thread:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message("Ich gehe nach Hause"))
        solve.assert_called_once()
        self.assertEqual(storage.status, TRADUZIONE_STATUS)


class TestTraduzioneResend(unittest.TestCase):
    def _run(self, storage, text):
        bot, captured, trigger = _handlers(storage)
        with patch("handlers.telegram.threading.Thread") as thread:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message(text))
        return bot, trigger

    def test_unsolved_resent_not_next(self):
        storage = FakeStorage()
        storage.exercise = "Traduci: domani piove."
        from types import SimpleNamespace
        with patch("handlers.telegram.traduzione_keyboard",
                   return_value="TRADUZIONE_KB"), patch(
                "services.exercise_format.InputRichMessage",
                lambda html: SimpleNamespace(html=html)):
            bot, trigger = self._run(storage, "/traduzione")
        trigger.assert_not_called()
        # One rich message, traduzione keyboard on it.
        bot.send_rich_message.assert_called_once()
        rich = bot.send_rich_message.call_args
        self.assertIn("domani piove", rich.args[1].html)
        self.assertEqual(rich.kwargs["reply_markup"], "TRADUZIONE_KB")
        self.assertEqual(storage.status, TRADUZIONE_STATUS)
        bot.send_message.assert_not_called()

    def test_nuovo_esercizio_discards_and_advances(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        storage.exercise = "Vecchio esercizio"
        bot, trigger = self._run(storage, "Nuovo esercizio")
        self.assertEqual(storage.exercise, "")
        trigger.assert_called_once()

    def test_solved_advances(self):
        storage = FakeStorage()
        storage.exercise = ""  # cleared by correction
        bot, trigger = self._run(storage, "/traduzione")
        trigger.assert_called_once()

    def test_exit_restores_card_before_home_keyboard(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        bot, captured, _ = _handlers(storage)
        order = []
        with patch("handlers.telegram.restore_progress_card",
                   side_effect=lambda *a: order.append("card")), \
                patch("handlers.telegram.home_keyboard",
                      return_value="HOME_KB"):
            captured["message"](_message("Traduco dopo"))
        self.assertEqual(order, ["card"])
        # Exactly one exit message, no progressi text, home
        # buttons (actual level A2) as last markup.
        self.assertEqual(bot.send_message.call_count, 1)
        self.assertNotIn(
            "progressi", bot.send_message.call_args.args[1])
        self.assertEqual(_sent_markups(bot)[-1], "HOME_KB")


class TestIdleFreeText(unittest.TestCase):
    def test_idle_text_discarded_with_practice_prompt(self):
        storage = FakeStorage(status="")
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.handle_student_solution") as solve, \
                patch("handlers.telegram.home_keyboard",
                      return_value="HOME_KB") as home:
            captured["message"](_message("Ich gehe nach Hause"))
        solve.assert_not_called()
        self.assertEqual(storage.status, "")
        self.assertEqual(bot.send_message.call_count, 1)
        sent = bot.send_message.call_args
        self.assertIn("Facciamo un po' di pratica?", sent.args[1])
        home.assert_called_once_with("A2")
        self.assertEqual(sent.kwargs.get("reply_markup"), "HOME_KB")

    def test_idle_help_describes_practice_prompt(self):
        from handlers.telegram import format_supported_inputs

        help_text = format_supported_inputs()
        self.assertIn("Fuori da ogni modalità", help_text)
        self.assertNotIn("Qualsiasi altro testo", help_text)


class TestLezioniMode(unittest.TestCase):
    def test_enter_keyboard_then_chiudi_exits(self):
        storage = FakeStorage()
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.send_lesson_list",
                return_value=True) as lesson, \
                patch("handlers.telegram.lezioni_keyboard",
                      return_value="LEZIONI_KB"):
            captured["message"](_message("/lezioni"))
        lesson.assert_called_once()
        self.assertEqual(storage.status, LEZIONI_STATUS)
        self.assertIn("LEZIONI_KB", _sent_markups(bot))

        with patch("handlers.telegram.restore_progress_card"):
            captured["message"](_message("Chiudi lezioni"))
        self.assertEqual(storage.status, "")
        self.assertEqual(storage.abandoned, 1)

    def test_reenter_lezioni_resends_exit_keyboard(self):
        storage = FakeStorage(status=LEZIONI_STATUS)
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.send_lesson_list",
                return_value=True), \
                patch("handlers.telegram.lezioni_keyboard",
                      return_value="LEZIONI_KB"):
            captured["message"](_message("/lezioni"))
        self.assertIn("LEZIONI_KB", _sent_markups(bot))

    def test_unavailable_lessons_fall_back_to_idle(self):
        storage = FakeStorage()
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.send_lesson_list",
                return_value=False), \
                patch("handlers.telegram.restore_progress_card"):
            captured["message"](_message("/lezioni"))
        self.assertEqual(storage.status, "")

    def test_switch_lezioni_to_traduzione_abandons_session(self):
        storage = FakeStorage(status=LEZIONI_STATUS)
        bot, captured, _trigger = _handlers(storage)
        with patch("handlers.telegram.threading.Thread") as thread:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message("/traduzione"))
        self.assertEqual(storage.status, TRADUZIONE_STATUS)
        self.assertEqual(storage.abandoned, 1)


class TestModeSwitches(unittest.TestCase):
    def test_lezioni_from_conversation_clears_history(self):
        storage = FakeStorage(status=CONVERSATION_STATUS)
        storage.history = [{"role": "user", "text": "x"}]
        bot, captured, _trigger = _handlers(storage)
        with patch(
                "handlers.telegram.send_lesson_list",
                return_value=True):
            captured["message"](_message("/lezioni"))
        self.assertEqual(storage.status, LEZIONI_STATUS)
        self.assertEqual(storage.history, [])

    def test_start_resets_any_mode_to_idle(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        bot, captured, _trigger = _handlers(storage)
        with patch("handlers.telegram.restore_progress_card"):
            captured["message"](_message("/start"))
        self.assertEqual(storage.status, "")

    def test_stop_exits_traduzione(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        bot, captured, _trigger = _handlers(storage)
        with patch("handlers.telegram.restore_progress_card"):
            captured["message"](_message("stop"))
        self.assertEqual(storage.status, "")


class TestOracleModeStatus(unittest.TestCase):
    def test_status_round_trip_all_modes(self):
        from tests.test_oracle_storage import make_storage

        storage, db = make_storage()
        storage.ensure_user(1)
        for status, db_value in [
                (TRADUZIONE_STATUS, "traduzione"),
                (LEZIONI_STATUS, "lezioni"),
                (CONVERSATION_STATUS, "conversation")]:
            storage.set_user_status(1, status)
            self.assertEqual(db.users[1]["status"], db_value)
            self.assertEqual(storage.get_user_status(1), status)
        # Conversation wrapper only reports conversation mode.
        storage.set_user_status(1, TRADUZIONE_STATUS)
        self.assertEqual(storage.get_conversation_status(1), "")
        storage.set_user_status(1, "")
        self.assertEqual(db.users[1]["status"], "idle")
        self.assertEqual(storage.get_user_status(1), "")


if __name__ == "__main__":
    unittest.main()


class TestStatusRoutingMatrix(unittest.TestCase):
    """Status x free-text: each mode interprets text itself."""

    def _run(self, storage, text):
        bot, captured, trigger = _handlers(storage)
        with patch("handlers.telegram.threading.Thread") as thread:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message(text))
        return bot, captured, trigger

    def test_traduzione_answer_not_intercepted_by_stale_lesson(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        storage.exercise = "Traduci: vado a casa."
        storage.lesson_session = {"session_id": 9, "state": "active"}
        with patch("handlers.telegram.handle_lesson_text_answer",
                   return_value=True) as lesson, \
                patch("handlers.telegram.handle_student_solution") as solve:
            self._run(storage, "Ich gehe nach Hause")
        lesson.assert_not_called()
        solve.assert_called_once()

    def test_idle_text_not_intercepted_by_stale_lesson(self):
        storage = FakeStorage(status="")
        storage.lesson_session = {"session_id": 9, "state": "active"}
        with patch("handlers.telegram.handle_lesson_text_answer",
                   return_value=True) as lesson:
            bot, _, _ = self._run(storage, "der Hund")
        lesson.assert_not_called()
        self.assertGreaterEqual(storage.abandoned, 1)
        self.assertIn("Facciamo un po' di pratica?",
                      bot.send_message.call_args.args[1])

    def test_lezioni_text_without_session_not_traduzione(self):
        storage = FakeStorage(status=LEZIONI_STATUS)
        with patch("handlers.telegram.handle_lesson_text_answer",
                   return_value=False), \
                patch("handlers.telegram.handle_student_solution") as solve:
            bot, _, _ = self._run(storage, "Ich gehe nach Hause")
        solve.assert_not_called()
        self.assertIn("Scegli un capitolo",
                      bot.send_message.call_args.args[1])
        self.assertEqual(storage.status, LEZIONI_STATUS)

    def test_lezioni_text_with_session_is_lesson_answer(self):
        storage = FakeStorage(status=LEZIONI_STATUS)
        with patch("handlers.telegram.handle_lesson_text_answer",
                   return_value=True) as lesson, \
                patch("handlers.telegram.handle_student_solution") as solve:
            self._run(storage, "der Hund")
        lesson.assert_called_once()
        solve.assert_not_called()

    def test_traduzione_text_without_exercise_serves_next(self):
        storage = FakeStorage(status=TRADUZIONE_STATUS)
        storage.exercise = ""
        with patch("handlers.telegram.handle_student_solution") as solve:
            _, _, trigger = self._run(storage, "Ich gehe")
        solve.assert_not_called()
        trigger.assert_called_once()
        self.assertEqual(storage.status, TRADUZIONE_STATUS)

    def test_home_label_escapes_wizard(self):
        storage = FakeStorage(status="")
        storage.wizard = {"step": "add_word", "data": {},
                          "expired": False}
        storage.exercise = "Traduci: piove."
        with patch("handlers.telegram.handle_personal_word_text",
                   return_value=True) as wizard:
            self._run(storage, "✏️ Traduzione")
        wizard.assert_not_called()
        self.assertIsNone(storage.wizard)
        self.assertEqual(storage.status, TRADUZIONE_STATUS)

    def test_slash_command_escapes_wizard_and_conversation(self):
        storage = FakeStorage(status=CONVERSATION_STATUS)
        storage.wizard = {"step": "add_word", "data": {},
                          "expired": False}
        storage.exercise = "Traduci: piove."
        with patch("handlers.telegram.handle_personal_word_text",
                   return_value=True) as wizard, \
                patch("handlers.telegram.handle_conversation_reply") as reply:
            self._run(storage, "/traduzione")
        wizard.assert_not_called()
        reply.assert_not_called()
        self.assertEqual(storage.status, TRADUZIONE_STATUS)

    def test_conversation_status_set_before_async_start(self):
        storage = FakeStorage(status=LEZIONI_STATUS)
        bot, captured, _ = _handlers(storage)
        # Thread never runs: status must already be conversation.
        with patch("handlers.telegram.threading.Thread") as thread:
            thread.return_value = MagicMock()
            captured["message"](_message("conversation"))
        self.assertEqual(storage.status, CONVERSATION_STATUS)
        self.assertGreaterEqual(storage.abandoned, 1)

    def test_enter_traduzione_abandons_diverged_lesson_session(self):
        storage = FakeStorage(status="")
        storage.lesson_session = {"session_id": 9, "state": "active"}
        storage.exercise = "Traduci: piove."
        self._run(storage, "/traduzione")
        self.assertEqual(storage.status, TRADUZIONE_STATUS)
        self.assertGreaterEqual(storage.abandoned, 1)


class TestTraduzioneEntryThenAnswer(unittest.TestCase):
    """Entry must persist status so the typed answer corrects.

    Regression: ck_user_status only allowed idle/conversation,
    so the traduzione write failed in Oracle, status stayed
    idle, and the answer got the practice prompt.
    """

    def test_home_button_entry_then_typed_answer_corrects(self):
        storage = FakeStorage(status="")
        storage.exercise = "Traduci: vado a casa."
        bot, captured, _ = _handlers(storage)
        with patch("handlers.telegram.threading.Thread") as thread, \
                patch("handlers.telegram.handle_student_solution") as solve:
            thread.side_effect = lambda target, args, daemon: MagicMock(
                start=lambda: target(*args))
            captured["message"](_message("✏️ Traduzione"))
            self.assertEqual(storage.status, TRADUZIONE_STATUS)
            captured["message"](_message("Ich gehe nach Hause"))
        solve.assert_called_once()
        sent = [c.args[1] for c in bot.send_message.call_args_list
                if len(c.args) > 1]
        self.assertFalse(any("Facciamo" in s for s in sent))

    def test_migration_0020_allows_all_mode_statuses(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "db", "migrations", "0020_mode_statuses.sql")
        with open(path) as fh:
            sql = fh.read().lower()
        for value in ("idle", "conversation", "traduzione", "lezioni"):
            self.assertIn(f"''{value}''", sql)
