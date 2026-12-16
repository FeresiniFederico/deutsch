"""Per-chat token-bucket rate limiter (services/rate_limit.py)."""
import json
import os
import unittest
from unittest import mock

from tests.stubs import install_stubs

install_stubs()

from services.rate_limit import PerChatRateLimiter, TokenBucketLimiter
from services.telegram_webhook import SECRET_HEADER, TelegramWebhook


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def message_update(chat_id=42, update_id=1):
    return {
        "update_id": update_id,
        "message": {"chat": {"id": chat_id}, "text": "ancora"},
    }


def callback_update(chat_id=42, update_id=1):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb1",
            "message": {"chat": {"id": chat_id}},
            "data": "fc:1:0:show",
        },
    }


class TokenBucketTest(unittest.TestCase):
    def test_burst_exhaustion_then_drop(self):
        clock = FakeClock()
        limiter = TokenBucketLimiter(5, 3.0, clock=clock)
        self.assertEqual([limiter.allow(42) for _ in range(5)],
                         [True] * 5)
        self.assertFalse(limiter.allow(42))
        self.assertFalse(limiter.allow(42))

    def test_refill_over_time(self):
        clock = FakeClock()
        limiter = TokenBucketLimiter(5, 3.0, clock=clock)
        for _ in range(5):
            limiter.allow(42)
        clock.advance(2.9)
        self.assertFalse(limiter.allow(42))
        clock.advance(0.2)  # one full token refilled
        self.assertTrue(limiter.allow(42))
        self.assertFalse(limiter.allow(42))

    def test_refill_caps_at_burst(self):
        clock = FakeClock()
        limiter = TokenBucketLimiter(5, 3.0, clock=clock)
        limiter.allow(42)
        clock.advance(3600)
        self.assertEqual([limiter.allow(42) for _ in range(6)],
                         [True] * 5 + [False])

    def test_per_chat_isolation(self):
        clock = FakeClock()
        limiter = TokenBucketLimiter(2, 3.0, clock=clock)
        limiter.allow(1)
        limiter.allow(1)
        self.assertFalse(limiter.allow(1))
        self.assertTrue(limiter.allow(2))


class CleanupSweepTest(unittest.TestCase):
    def make(self, clock):
        return TokenBucketLimiter(
            5, 3.0, clock=clock, max_entries=3,
            idle_seconds=3600, sweep_interval_seconds=300,
        )

    def test_sweep_deletes_idle_entries_only_when_oversized(self):
        clock = FakeClock()
        limiter = self.make(clock)
        for chat_id in (1, 2, 3):
            limiter.allow(chat_id)
        clock.advance(7200)  # 1..3 idle > 1h
        limiter.allow(4)  # size 3, not > max: no sweep yet
        self.assertEqual(len(limiter._buckets), 4)
        limiter.allow(5)  # oversized: sweep deletes 1..3
        self.assertEqual(sorted(limiter._buckets), [4, 5])

    def test_sweep_guard_skips_rescan_within_interval(self):
        clock = FakeClock()
        limiter = self.make(clock)
        for chat_id in (1, 2, 3, 4):
            limiter.allow(chat_id)
        limiter.allow(5)  # oversized, sweep runs, none idle
        self.assertEqual(len(limiter._buckets), 5)
        clock.advance(7200)  # now 1..5 idle, but...
        limiter.allow(6)  # ...sweep guard: last sweep <300s? No:
        # 7200s passed, so this sweep does run and deletes 1..5.
        self.assertEqual(sorted(limiter._buckets), [6])
        for chat_id in (7, 8, 9):
            limiter.allow(chat_id)
        clock.advance(7200)
        # Force last sweep recent relative to a new oversized state
        limiter._last_sweep = clock.now - 10
        limiter.allow(10)
        self.assertIn(7, limiter._buckets)  # guard held, no sweep


class PerChatRateLimiterTest(unittest.TestCase):
    def test_callback_bucket_independent_of_messages(self):
        clock = FakeClock()
        limiter = PerChatRateLimiter(clock=clock)
        for i in range(5):
            self.assertTrue(limiter.allow_update(
                message_update(update_id=i)))
        self.assertFalse(limiter.allow_update(message_update()))
        # Flashcards still flippable: own burst of 20.
        for i in range(20):
            self.assertTrue(limiter.allow_update(
                callback_update(update_id=100 + i)))
        self.assertFalse(limiter.allow_update(callback_update()))
        clock.advance(0.5)
        self.assertTrue(limiter.allow_update(callback_update()))

    def test_update_without_chat_id_passes(self):
        limiter = PerChatRateLimiter(clock=FakeClock())
        self.assertTrue(limiter.allow_update({"update_id": 1}))
        self.assertTrue(limiter.allow_update({}))

    def test_drop_logs_chat_id(self):
        limiter = PerChatRateLimiter(
            burst=1, refill_seconds=3.0, clock=FakeClock(),
        )
        limiter.allow_update(message_update(chat_id=99))
        with self.assertLogs("deutsch_bot.rate_limit",
                             level="INFO") as logs:
            self.assertFalse(
                limiter.allow_update(message_update(chat_id=99)))
        self.assertIn("99", logs.output[0])


class WebhookIntegrationTest(unittest.TestCase):
    def test_limited_update_not_dispatched_but_answered_200(self):
        dispatched = []
        webhook = TelegramWebhook(
            secret="s3cret",
            dispatch=dispatched.append,
            rate_limiter=PerChatRateLimiter(
                burst=1, refill_seconds=3.0, clock=FakeClock(),
            ),
        )
        headers = {SECRET_HEADER: "s3cret"}
        status, _ = webhook.handle(
            headers, json.dumps(message_update(update_id=1)).encode())
        self.assertEqual(status, 200)
        status, body = webhook.handle(
            headers, json.dumps(message_update(update_id=2)).encode())
        self.assertEqual(status, 200)
        self.assertIn(b"rate_limited", body)
        self.assertEqual(len(dispatched), 1)


class ConfigDefaultsTest(unittest.TestCase):
    def test_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in (
                "RATE_LIMIT_BURST", "RATE_LIMIT_REFILL_SECONDS",
                "RATE_LIMIT_CALLBACK_BURST",
                "RATE_LIMIT_CALLBACK_REFILL_SECONDS",
            ):
                os.environ.pop(name, None)
            import importlib

            import config
            importlib.reload(config)
            self.assertEqual(config.settings.rate_limit_burst, 5)
            self.assertEqual(
                config.settings.rate_limit_refill_seconds, 3.0)
            self.assertEqual(
                config.settings.rate_limit_callback_burst, 20)
            self.assertEqual(
                config.settings.rate_limit_callback_refill_seconds,
                0.5,
            )

    def test_env_override_and_invalid_fallback(self):
        import importlib

        import config
        with mock.patch.dict(os.environ, {
            "RATE_LIMIT_BURST": "2",
            "RATE_LIMIT_REFILL_SECONDS": "bogus",
            "RATE_LIMIT_CALLBACK_REFILL_SECONDS": "-1",
        }):
            importlib.reload(config)
            self.assertEqual(config.settings.rate_limit_burst, 2)
            self.assertEqual(
                config.settings.rate_limit_refill_seconds, 3.0)
            self.assertEqual(
                config.settings.rate_limit_callback_refill_seconds,
                0.5,
            )
        importlib.reload(config)


if __name__ == "__main__":
    unittest.main()
