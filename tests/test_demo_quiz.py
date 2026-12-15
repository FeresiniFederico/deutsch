"""
Tests for the static demo quiz (handlers/demo_quiz.py) and its
wiring in handlers/telegram.py.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from handlers.demo_quiz import (
    QUESTIONS,
    feedback_buttons,
    final_buttons,
    format_feedback,
    format_final,
    format_question,
    handle_demo_callback,
    question_buttons,
    start_demo_quiz,
)
from services.telegram_webhook import ALLOWED_UPDATES


def _call(data, chat_id=123, message_id=7):
    call = MagicMock()
    call.id = "cb1"
    call.data = data
    call.message.chat.id = chat_id
    call.message.message_id = message_id
    return call


class TestDemoQuizContent(unittest.TestCase):
    def test_three_a2_questions_with_feedback_per_option(self):
        self.assertEqual(len(QUESTIONS), 3)
        for q in QUESTIONS:
            self.assertEqual(len(q.options), 4)
            self.assertEqual(len(q.feedback), len(q.options))
            self.assertTrue(all(q.feedback))
            self.assertIn(q.correct, range(len(q.options)))

    def test_question_shows_progress_and_topic(self):
        text = format_question(1)
        self.assertIn("2/3", text)
        self.assertIn(QUESTIONS[1].topic, text)

    def test_buttons_encode_question_option_score(self):
        rows = question_buttons(0, 0)
        self.assertEqual(
            [row[0][0] for row in rows], list(QUESTIONS[0].options)
        )
        self.assertEqual(rows[0][0][1], "dq:a:0:0:0")
        self.assertEqual(rows[3][0][1], "dq:a:0:3:0")

    def test_feedback_buttons_next_then_result(self):
        self.assertEqual(feedback_buttons(0, 1)[0][0][1], "dq:n:1:1")
        self.assertEqual(feedback_buttons(2, 3)[0][0][1], "dq:n:3:3")
        self.assertEqual(final_buttons()[0][0][1], "dq:r")

    def test_wrong_answer_feedback_is_specific(self):
        # "habe" (option 1) explains the sein-auxiliary rule.
        text = format_feedback(0, 1, 0)
        self.assertIn("Non proprio", text)
        self.assertIn("movimento", text)
        self.assertIn("Punteggio: 0/1", text)

    def test_final_score_text(self):
        self.assertIn("3/3", format_final(3))
        self.assertIn("1/3", format_final(1))


class TestDemoQuizFlow(unittest.TestCase):
    def test_start_sends_first_question_with_keyboard(self):
        bot = MagicMock()
        start_demo_quiz(bot, 123)
        bot.send_message.assert_called_once()
        args, kwargs = bot.send_message.call_args
        self.assertEqual(args[0], 123)
        self.assertIn("1/3", args[1])
        self.assertIn("reply_markup", kwargs)

    def test_correct_answer_edits_to_feedback_with_score(self):
        bot = MagicMock()
        self.assertTrue(handle_demo_callback(bot, _call("dq:a:0:0:0")))
        bot.answer_callback_query.assert_called_once()
        text = bot.edit_message_text.call_args[0][0]
        self.assertIn("Giusto", text)
        self.assertIn("Punteggio: 1/1", text)

    def test_wrong_answer_keeps_score(self):
        bot = MagicMock()
        handle_demo_callback(bot, _call("dq:a:1:1:1"))
        text = bot.edit_message_text.call_args[0][0]
        self.assertIn("Non proprio", text)
        self.assertIn("Punteggio: 1/2", text)

    def test_next_and_final_and_restart(self):
        bot = MagicMock()
        handle_demo_callback(bot, _call("dq:n:1:1"))
        self.assertIn("2/3", bot.edit_message_text.call_args[0][0])

        handle_demo_callback(bot, _call("dq:n:3:2"))
        self.assertIn("2/3", bot.edit_message_text.call_args[0][0])
        self.assertIn("finito", bot.edit_message_text.call_args[0][0])

        handle_demo_callback(bot, _call("dq:r"))
        self.assertIn("1/3", bot.edit_message_text.call_args[0][0])

    def test_malformed_callback_answered_and_ignored(self):
        bot = MagicMock()
        self.assertTrue(handle_demo_callback(bot, _call("dq:a:x:y:z")))
        bot.answer_callback_query.assert_called_once()
        bot.edit_message_text.assert_not_called()

    def test_out_of_range_callback_ignored(self):
        bot = MagicMock()
        handle_demo_callback(bot, _call("dq:a:9:0:0"))
        handle_demo_callback(bot, _call("dq:a:0:9:0"))
        bot.edit_message_text.assert_not_called()

    def test_foreign_callback_not_ours(self):
        bot = MagicMock()
        self.assertFalse(handle_demo_callback(bot, _call("other:1")))
        bot.answer_callback_query.assert_not_called()

    def test_tampered_score_is_clamped(self):
        bot = MagicMock()
        handle_demo_callback(bot, _call("dq:a:0:0:99"))
        text = bot.edit_message_text.call_args[0][0]
        self.assertIn("Punteggio: 1/1", text)


class TestDemoQuizWiring(unittest.TestCase):
    def test_webhook_delivers_callback_queries(self):
        self.assertEqual(ALLOWED_UPDATES, ["message", "callback_query"])

    def _handlers(self):
        from handlers.telegram import register_handlers

        bot = MagicMock()
        captured = {}

        def message_handler(func=None):
            def decorator(fn):
                captured["message"] = fn
                return fn

            return decorator

        def callback_handler(func=None):
            def decorator(fn):
                # First registered wins here (demo quiz); the UX
                # callback handler registers second.
                captured.setdefault("callback", fn)
                captured.setdefault("callback_func", func)
                return fn

            return decorator

        bot.message_handler.side_effect = message_handler
        bot.callback_query_handler.side_effect = callback_handler
        storage = MagicMock()
        storage.get_conversation_status.return_value = ""
        register_handlers(
            bot=bot,
            storage=storage,
            gemini=MagicMock(),
            trigger_morning_task_fn=MagicMock(),
        )
        return bot, captured

    def _message(self, text):
        message = MagicMock()
        message.text = text
        message.chat.id = 123
        message.message_id = 1
        return message

    def test_demoquiz_command_starts_quiz(self):
        bot, captured = self._handlers()
        with patch("handlers.telegram.start_demo_quiz") as start:
            captured["message"](self._message("/demoquiz"))
            captured["message"](self._message("demoquiz"))
        self.assertEqual(start.call_count, 2)

    def test_callback_handler_registered_for_dq_data(self):
        _bot, captured = self._handlers()
        func = captured["callback_func"]
        self.assertTrue(func(_call("dq:r")))
        self.assertFalse(func(_call("zz:r")))
        with patch("handlers.telegram.handle_demo_callback") as handle:
            captured["callback"](_call("dq:r"))
        handle.assert_called_once()


if __name__ == "__main__":
    unittest.main()
