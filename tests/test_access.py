"""
Tests for the access (authorization) service and the 'test pay' feature.
"""

import os
import sys

# Make the repository root importable, then install the shared test
# stubs (see tests/stubs.py) before importing any production module.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock


from services.access import AccessService, AccessTier, DbAccessService
from services import create_default_access_service
from handlers.telegram import register_handlers, handle_test_pay_command


class FixedTierAccess(AccessService):
    """Access stub returning the same tier for every chat."""

    def __init__(self, tier):
        self._tier = tier

    def get_tier(self, chat_id):
        return self._tier


class FakeBot:
    """Minimal TeleBot stand-in capturing handlers and outgoing messages."""

    def __init__(self):
        self.handler = None
        self.replies = []
        self.sent = []

    def message_handler(self, func=None):
        def decorator(fn):
            self.handler = fn
            return fn
        return decorator

    def callback_query_handler(self, func=None):
        def decorator(fn):
            self.callback_handler = fn
            return fn
        return decorator

    def reply_to(self, message, text, **kwargs):
        self.replies.append(text)

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


def make_message(text, chat_id=999):
    return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id), message_id=1)


def dispatch(text, access, chat_id=999):
    """Registers handlers on a FakeBot with the given access service and feeds one message."""
    bot = FakeBot()
    trigger = MagicMock()
    register_handlers(bot=bot, storage=MagicMock(), gemini=MagicMock(),
                      trigger_morning_task_fn=trigger, access=access)
    bot.handler(make_message(text, chat_id))
    return bot, trigger


class TestAccessService(unittest.TestCase):
    def test_default_is_db_backed_unknown_chat_free(self):
        storage = MagicMock()
        storage.get_user_tier.return_value = "free"
        access = create_default_access_service(storage)
        self.assertIsInstance(access, DbAccessService)
        for chat_id in (1, 999, "12345", -100123):
            with self.subTest(chat_id=chat_id):
                self.assertIs(access.get_tier(chat_id), AccessTier.FREE)
                self.assertTrue(access.is_allowed(chat_id))
                self.assertFalse(access.is_paying(chat_id))
                self.assertFalse(access.can_use_paying_features(chat_id))

    def test_interface_cannot_be_instantiated_directly(self):
        with self.assertRaises(TypeError):
            AccessService()

    def test_tier_values(self):
        self.assertEqual(AccessTier.FREE.value, "free")
        self.assertEqual(AccessTier.PAYING.value, "paying")
        self.assertEqual(AccessTier.BLOCKED.value, "blocked")


class TestTestPayCommand(unittest.TestCase):
    def test_paying_chat_gets_the_feature(self):
        bot = FakeBot()
        handle_test_pay_command(bot, 42, FixedTierAccess(AccessTier.PAYING))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("Test pay riuscito", bot.sent[0][1])

    def test_free_chat_gets_paying_only_message(self):
        bot, _trigger = dispatch("test pay", FixedTierAccess(AccessTier.FREE))
        self.assertEqual(len(bot.sent), 1)
        text = bot.sent[0][1]
        self.assertIn("piano a pagamento", text)
        self.assertIn("free", text)

    def test_test_pay_is_case_insensitive(self):
        bot, _trigger = dispatch("Test Pay", FixedTierAccess(AccessTier.FREE))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("piano a pagamento", bot.sent[0][1])


class TestAccessGuard(unittest.TestCase):
    def test_blocked_chat_gets_no_feature(self):
        bot, trigger = dispatch("traduzione", FixedTierAccess(AccessTier.BLOCKED))
        time.sleep(0.2)
        trigger.assert_not_called()
        self.assertEqual(len(bot.replies), 1)
        self.assertIn("Non sei autorizzato", bot.replies[0])
        self.assertEqual(bot.sent, [])

    def test_blocked_chat_cannot_use_test_pay(self):
        bot, _trigger = dispatch("test pay", FixedTierAccess(AccessTier.BLOCKED))
        self.assertEqual(bot.sent, [])
        self.assertIn("Non sei autorizzato", bot.replies[0])

    def test_free_chat_can_use_current_features(self):
        bot, trigger = dispatch("traduzione", FixedTierAccess(AccessTier.FREE))
        time.sleep(0.3)
        self.assertTrue(any("traduzione" in t for _c, t in bot.sent))
        trigger.assert_called_once()

    def test_paying_chat_also_passes_the_guard(self):
        bot, _trigger = dispatch("test pay", FixedTierAccess(AccessTier.PAYING))
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("Test pay riuscito", bot.sent[0][1])


if __name__ == "__main__":
    unittest.main()
