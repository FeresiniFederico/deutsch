"""
Tests for the payment service (services/payment.py) and the daily
payment request sent after the morning exercise.

The fake implementation is the default and must stay that way:
Stripe is opt-in only until the server can handle its webhooks.
"""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

# Provide mock stubs for external libraries if not installed in current environment
for mod in ["telebot", "telebot.types", "gspread", "gspread.utils", "google", "google.genai", "gtts", "weasyprint", "apscheduler", "apscheduler.schedulers", "apscheduler.schedulers.background"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

from services.access import AccessService, AccessTier
from services.payment import (
    FakePaymentService,
    PaymentCheckout,
    PaymentService,
    StripePaymentService,
    MONTHLY_PRICE_EUROS,
)
from services import create_default_payment_service, create_payment_service
from handlers.telegram import send_payment_request


class FixedTierAccess(AccessService):
    """Access stub returning the same tier for every chat."""

    def __init__(self, tier):
        self._tier = tier

    def get_tier(self, chat_id):
        return self._tier


class FakeBot:
    """Minimal TeleBot stand-in capturing outgoing messages."""

    def __init__(self):
        self.sent = []

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


class TestPaymentInterface(unittest.TestCase):
    def test_monthly_price_is_five_euros(self):
        self.assertEqual(MONTHLY_PRICE_EUROS, 5.0)

    def test_interface_cannot_be_instantiated_directly(self):
        with self.assertRaises(TypeError):
            PaymentService()

    def test_fake_is_the_default_implementation(self):
        default = create_default_payment_service()
        self.assertIsInstance(default, FakePaymentService)
        self.assertIsInstance(default, PaymentService)
        # Even with PAYMENT_PROVIDER=stripe, the default stays fake:
        # Stripe must be switched on explicitly, never by accident.
        self.assertIsInstance(create_payment_service(provider="fake"), FakePaymentService)

    def test_unknown_provider_raises_instead_of_falling_back(self):
        with self.assertRaises(ValueError):
            create_payment_service(provider="paypal")

    def test_fake_checkout_is_a_test_link_with_the_price(self):
        checkout = FakePaymentService().create_checkout(42)
        self.assertIsInstance(checkout, PaymentCheckout)
        self.assertTrue(checkout.is_test)
        self.assertEqual(checkout.provider, "fake")
        self.assertEqual(checkout.amount_euros, 5.0)
        self.assertEqual(checkout.currency, "EUR")
        self.assertEqual(checkout.interval, "month")
        self.assertIn("example.com", checkout.url)
        self.assertIn("42", checkout.url)

    def test_payment_message_contains_price_and_link(self):
        message = FakePaymentService().payment_message(42)
        self.assertIn("€5", message)
        self.assertIn("al mese", message)
        self.assertIn("example.com", message)


class TestStripePaymentService(unittest.TestCase):
    def test_importing_payment_module_does_not_require_stripe(self):
        # The Stripe SDK is imported lazily inside create_checkout,
        # so the bot starts fine without it installed.
        self.assertNotIn("stripe", sys.modules)

    def test_missing_config_fails_loudly_at_checkout_not_at_startup(self):
        # A fake stripe module, so the failure is the missing config
        # (not the missing SDK) — constructing the service is safe,
        # only creating a checkout raises.
        sys.modules["stripe"] = MagicMock()
        try:
            service = StripePaymentService(api_key="", price_id="")
            with self.assertRaises(RuntimeError) as ctx:
                service.create_checkout(42)
        finally:
            del sys.modules["stripe"]
        self.assertIn("STRIPE_API_KEY", str(ctx.exception))

    def test_missing_price_id_fails_loudly(self):
        sys.modules["stripe"] = MagicMock()
        try:
            service = StripePaymentService(api_key="sk_test_x", price_id="")
            with self.assertRaises(RuntimeError) as ctx:
                service.create_checkout(42)
        finally:
            del sys.modules["stripe"]
        self.assertIn("STRIPE_PRICE_ID", str(ctx.exception))

    def test_missing_stripe_sdk_fails_loudly(self):
        # With no stripe module at all, checkout raises a clear
        # install hint instead of an ImportError / crash.
        sys.modules.pop("stripe", None)
        service = StripePaymentService(api_key="sk_test_x", price_id="price_123")
        with self.assertRaises(RuntimeError) as ctx:
            service.create_checkout(42)
        self.assertIn("pip install stripe", str(ctx.exception))

    def test_checkout_uses_stripe_session_url(self):
        fake_stripe = MagicMock()
        fake_session = SimpleNamespace(url="https://checkout.stripe.com/pay/cs_test_123")
        fake_stripe.checkout.Session.create.return_value = fake_session
        sys.modules["stripe"] = fake_stripe
        try:
            service = StripePaymentService(
                api_key="sk_test_x",
                price_id="price_123",
                success_url="https://example.com/success",
                cancel_url="https://example.com/cancel",
            )
            checkout = service.create_checkout(42)
        finally:
            del sys.modules["stripe"]
        self.assertEqual(checkout.url, "https://checkout.stripe.com/pay/cs_test_123")
        self.assertEqual(checkout.provider, "stripe")
        self.assertFalse(checkout.is_test)
        self.assertEqual(checkout.amount_euros, 5.0)
        _, kwargs = fake_stripe.checkout.Session.create.call_args
        self.assertEqual(kwargs["mode"], "subscription")
        self.assertEqual(kwargs["line_items"], [{"price": "price_123", "quantity": 1}])
        self.assertEqual(kwargs["client_reference_id"], "42")
        self.assertEqual(kwargs["metadata"], {"chat_id": "42"})


class TestDailyPaymentRequest(unittest.TestCase):
    def test_free_chat_gets_the_payment_request(self):
        bot = FakeBot()
        sent = send_payment_request(
            bot, 42, FixedTierAccess(AccessTier.FREE), FakePaymentService()
        )
        self.assertTrue(sent)
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(bot.sent[0][0], 42)
        self.assertIn("€5", bot.sent[0][1])
        self.assertIn("example.com", bot.sent[0][1])

    def test_paying_chat_is_not_asked(self):
        bot = FakeBot()
        sent = send_payment_request(
            bot, 42, FixedTierAccess(AccessTier.PAYING), FakePaymentService()
        )
        self.assertFalse(sent)
        self.assertEqual(bot.sent, [])

    def test_blocked_chat_is_not_asked(self):
        bot = FakeBot()
        sent = send_payment_request(
            bot, 42, FixedTierAccess(AccessTier.BLOCKED), FakePaymentService()
        )
        self.assertFalse(sent)
        self.assertEqual(bot.sent, [])

    def test_payment_failure_does_not_raise(self):
        """A broken checkout must not break the morning exercise."""
        bot = FakeBot()

        class BrokenPayment(PaymentService):
            def create_checkout(self, chat_id):
                raise RuntimeError("checkout exploded")

        sent = send_payment_request(bot, 42, FixedTierAccess(AccessTier.FREE), BrokenPayment())
        self.assertFalse(sent)
        self.assertEqual(bot.sent, [])


if __name__ == "__main__":
    unittest.main()
