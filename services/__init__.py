"""Services package for storage, access, payments, Gemini LLM, and TTS."""
from services.storage import StorageService
from services.access import AccessService, AccessTier, DefaultAccessService
from services.payment import (
    FakePaymentService,
    PaymentCheckout,
    PaymentService,
    StripePaymentService,
)
from services.sheets import SheetsService, GoogleSheetsStorage
from services.gemini import GeminiService
from services.tts import create_audio_buffer

__all__ = [
    "AccessService",
    "AccessTier",
    "DefaultAccessService",
    "create_default_access_service",
    "FakePaymentService",
    "PaymentCheckout",
    "PaymentService",
    "StripePaymentService",
    "create_default_payment_service",
    "create_payment_service",
    "StorageService",
    "SheetsService",
    "GoogleSheetsStorage",
    "create_default_storage",
    "GeminiService",
    "create_audio_buffer",
]


def create_default_storage() -> StorageService:
    """Returns the default storage backend.

    Today this is Google Sheets. To migrate to another storage
    system, implement ``StorageService`` and return that
    implementation here instead — no other code needs to change.
    """
    return SheetsService()


def create_default_access_service() -> AccessService:
    """Returns the default access (authorization) service.

    Today every chat is on the free plan. To change the policy,
    implement ``AccessService`` and return that implementation
    here instead — no other code needs to change.
    """
    return DefaultAccessService()


def create_payment_service(provider: str | None = None) -> PaymentService:
    """Returns the payment service for ``provider``.

    ``"fake"`` (the default) returns :class:`FakePaymentService`,
    which hands out a fake ``example.com`` checkout link and never
    takes money. ``"stripe"`` returns :class:`StripePaymentService`;
    it is opt-in only, because the server cannot yet handle Stripe
    webhooks — see ``services/payment.py`` before enabling it.
    An unknown provider raises ``ValueError`` instead of silently
    falling back to a real payment provider.
    """
    from config import settings

    name = (provider if provider is not None else settings.payment_provider).strip().lower()
    if name == "fake":
        return FakePaymentService()
    if name == "stripe":
        return StripePaymentService()
    raise ValueError(
        f"Unknown payment provider: {name!r} (expected 'fake' or 'stripe')"
    )


def create_default_payment_service() -> PaymentService:
    """Returns the default payment service.

    Today this is always the fake implementation, even if
    ``PAYMENT_PROVIDER`` is set to something else in the
    environment: Stripe must be switched on explicitly via
    ``create_payment_service(provider="stripe")`` (or by changing
    this function deliberately), never by accident, because the
    server cannot handle Stripe webhooks yet.
    """
    return FakePaymentService()
