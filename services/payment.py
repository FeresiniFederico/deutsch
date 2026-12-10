"""
Payment service for the German learning bot.

This service is the interface to the payment provider. It is used
after the daily exercise to ask chats on the ``free`` plan to
subscribe for EUR 5 per month. Paying chats are never asked, and
the check itself lives in the access service
(``services/access.py``): this module only knows how to create a
checkout and how to word the request.

Interface
---------
Every implementation must provide :meth:`PaymentService.create_checkout`,
which returns a :class:`PaymentCheckout` describing where the chat
can pay. :meth:`PaymentService.payment_message` is shared by all
implementations, so the wording stays the same whatever the
provider is.

Implementations
---------------
- :class:`FakePaymentService` — the default. It returns a clearly
  fake ``example.com`` link and never contacts a payment provider.
  Use it for development and until the real provider is wired up.
- :class:`StripePaymentService` — the real Stripe implementation.
  It creates a Stripe Checkout Session in ``subscription`` mode.
  It is **not** the default, and it must stay opt-in until the
  server can handle Stripe webhooks: without a webhook endpoint
  there is nothing that turns a completed payment into a
  ``paying`` tier in the access service, so a Stripe checkout
  today would take money without unlocking anything.

  The Stripe implementation is also lazy and fail-safe by design:

  - ``stripe`` is imported only inside :meth:`create_checkout`,
    never at module import time, so importing this module (and
    starting the bot) never crashes when the Stripe SDK is not
    installed.
  - Constructing :class:`StripePaymentService` never contacts
    Stripe and never requires configuration; missing
    ``STRIPE_API_KEY`` / ``STRIPE_PRICE_ID`` (or a missing SDK)
    raises a clear ``RuntimeError`` only when a checkout is
    actually requested.

  To enable Stripe later:

  1. ``pip install stripe`` (it is deliberately *not* in
     ``requirements.txt`` yet) and set ``STRIPE_API_KEY``,
     ``STRIPE_PRICE_ID``, ``STRIPE_SUCCESS_URL`` and
     ``STRIPE_CANCEL_URL``.
  2. Implement a webhook endpoint that listens for Stripe
     subscription events and updates the chat's tier to
     ``paying`` in the access service.
  3. Only then return :class:`StripePaymentService` from
     ``services.create_payment_service(provider="stripe")`` — or
     set ``PAYMENT_PROVIDER=stripe`` — and deploy.
"""
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass

from config import settings

logger = logging.getLogger(__name__)

MONTHLY_PRICE_EUROS = 5.0
MONTHLY_PRICE_CURRENCY = "EUR"
MONTHLY_PRICE_INTERVAL = "month"


@dataclass(frozen=True)
class PaymentCheckout:
    """A checkout a chat can use to subscribe.

    ``url`` is where the chat pays, ``is_test`` marks checkouts
    that do not take real money (the fake implementation), and
    ``provider`` names the implementation that created it.
    """

    url: str
    amount_euros: float = MONTHLY_PRICE_EUROS
    currency: str = MONTHLY_PRICE_CURRENCY
    interval: str = MONTHLY_PRICE_INTERVAL
    provider: str = "fake"
    is_test: bool = True


class PaymentService(ABC):
    """Interface to the payment provider."""

    @abstractmethod
    def create_checkout(self, chat_id: int | str) -> PaymentCheckout:
        """Creates a checkout for ``chat_id`` and returns it."""

    def payment_message(self, chat_id: int | str) -> str:
        """Builds the subscription request sent after the exercise.

        Shared by every implementation, so the wording (and the
        EUR 5/month price) does not depend on the provider.
        """
        checkout = self.create_checkout(chat_id)
        return (
            "💳 Piano gratuito — passa al piano a pagamento\n\n"
            "Stai usando il piano gratuito. Per continuare con tutte "
            "le funzioni, abbonati per "
            f"€{checkout.amount_euros:.0f} al mese "
            f"({checkout.currency}, rinnovo {checkout.interval}).\n\n"
            f"👉 Paga qui: {checkout.url}"
        )


class FakePaymentService(PaymentService):
    """Default implementation: a fake checkout, no real payment.

    Returns a clearly fake ``example.com`` link. It never contacts
    any payment provider and never takes money.
    """

    def __init__(self, base_url: str | None = None):
        self._base_url = base_url or settings.fake_payment_url

    def create_checkout(self, chat_id: int | str) -> PaymentCheckout:
        url = f"{self._base_url}?chat_id={chat_id}"
        logger.info("Fake checkout created for chat %s: %s", chat_id, url)
        return PaymentCheckout(url=url, provider="fake", is_test=True)


class StripePaymentService(PaymentService):
    """Stripe implementation: a real Checkout Session (subscription).

    Opt-in only — see the module docstring. Constructing this class
    is cheap and safe (no network, no config required yet); the
    Stripe SDK is imported lazily and the configuration is checked
    only when a checkout is created, so a misconfigured Stripe
    setup fails loudly at checkout time instead of crashing the
    bot at startup.
    """

    def __init__(
        self,
        api_key: str | None = None,
        price_id: str | None = None,
        success_url: str | None = None,
        cancel_url: str | None = None,
    ):
        self._api_key = api_key if api_key is not None else settings.stripe_api_key
        self._price_id = price_id if price_id is not None else settings.stripe_price_id
        self._success_url = (
            success_url if success_url is not None else settings.stripe_success_url
        )
        self._cancel_url = (
            cancel_url if cancel_url is not None else settings.stripe_cancel_url
        )

    def create_checkout(self, chat_id: int | str) -> PaymentCheckout:
        try:
            import stripe
        except ImportError as e:
            raise RuntimeError(
                "Stripe is not installed: run `pip install stripe` to "
                "enable the Stripe payment implementation."
            ) from e

        if not self._api_key:
            raise RuntimeError(
                "Stripe is not configured: set STRIPE_API_KEY to enable "
                "the Stripe payment implementation."
            )
        if not self._price_id:
            raise RuntimeError(
                "Stripe is not configured: set STRIPE_PRICE_ID (the "
                "EUR 5/month subscription price) to enable the Stripe "
                "payment implementation."
            )

        stripe.api_key = self._api_key
        session = stripe.checkout.Session.create(
            mode="subscription",
            line_items=[{"price": self._price_id, "quantity": 1}],
            client_reference_id=str(chat_id),
            metadata={"chat_id": str(chat_id)},
            success_url=self._success_url or None,
            cancel_url=self._cancel_url or None,
        )
        if not session.url:
            raise RuntimeError("Stripe did not return a checkout URL.")
        logger.info("Stripe checkout created for chat %s", chat_id)
        return PaymentCheckout(
            url=session.url,
            provider="stripe",
            is_test=False,
        )
