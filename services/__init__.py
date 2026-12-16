"""Services package for storage, access, payments, Gemini LLM, and TTS."""
import logging

from services.storage import StorageService
from services.access import (
    AccessService,
    AccessTier,
    DbAccessService,
)
from services.payment import (
    FakePaymentService,
    PaymentCheckout,
    PaymentService,
    StripePaymentService,
)
from services.oracle_storage import OracleStorage
from services.daily_pregen import iter_user_chunks
from services.gemini import GeminiService
from services.tts import create_audio_buffer

logger = logging.getLogger(__name__)

__all__ = [
    "AccessService",
    "AccessTier",
    "DbAccessService",
    "create_access_service",
    "create_default_access_service",
    "FakePaymentService",
    "PaymentCheckout",
    "PaymentService",
    "StripePaymentService",
    "create_default_payment_service",
    "create_payment_service",
    "StorageService",
    "OracleStorage",
    "create_storage",
    "StorageConfigError",
    "create_default_storage",
    "iter_user_chunks",
    "GeminiService",
    "create_audio_buffer",
]


def _oracle_config_from_settings() -> dict:
    from config import settings

    config = {
        "user": settings.oracle_db_user,
        "password": settings.oracle_db_password,
        "dsn": settings.oracle_db_dsn,
        "wallet_dir": settings.oracle_wallet_dir,
        "wallet_password": settings.oracle_wallet_password,
        "pool_max": settings.oracle_pool_max,
        "default_chat_id": settings.telegram_chat_id or None,
        # Non-secret: schema owning the tables (default ADMIN);
        # pooled connections ALTER SESSION SET CURRENT_SCHEMA
        # to it, since the bot connects as deutsch_app.
        "schema": getattr(settings, "oracle_db_schema", "ADMIN") or "ADMIN",
    }
    # Overlay OCI Vault values fetched in memory at startup via
    # instance principal (services/vault_secrets.py). The secret
    # OCIDs are non-secret identifiers from the environment; the
    # explicit ORACLE_DB_* env values above stay as the fallback
    # when Vault is unconfigured or unreachable. getattr keeps
    # older settings objects (and test doubles) working.
    secret_ocids = {
        "user": getattr(settings, "oracle_db_user_secret_ocid", ""),
        "password": getattr(
            settings, "oracle_db_password_secret_ocid", ""),
        "dsn": getattr(settings, "oracle_db_dsn_secret_ocid", ""),
        "wallet_password": getattr(
            settings, "oracle_wallet_password_secret_ocid", ""),
    }
    if any(str(ocid or "").strip() for ocid in secret_ocids.values()):
        from services.vault_secrets import resolve_oracle_config

        config = resolve_oracle_config(config, secret_ocids)
    return config


class StorageConfigError(RuntimeError):
    """Oracle configuration missing/invalid: fail closed.

    Raised at startup instead of serving stale/wrong state from
    a fallback backend (the Google Sheets rollback was removed
    2026-12-16). The process exits, systemd restarts it, and
    /healthz stays down until the configuration is fixed -- a
    loud failure, never a silently degraded bot.
    """


def create_storage(oracle_config: dict | None = None) -> StorageService:
    """Returns the Oracle storage backend (the only backend).

    Configuration comes from OCI Vault secret OCIDs and/or the
    explicit ORACLE_DB_USER / ORACLE_DB_PASSWORD / ORACLE_DB_DSN
    env values, plus ORACLE_WALLET_DIR. If any required value is
    missing -- Vault unconfigured/unreachable and no explicit
    env fallback -- log critically and raise StorageConfigError
    so the process exits instead of serving wrong state.
    """
    config = (
        oracle_config if oracle_config is not None
        else _oracle_config_from_settings()
    )
    missing = [
        key for key in ("user", "password", "dsn", "wallet_dir")
        if not str(config.get(key) or "").strip()
    ]
    if missing:
        logger.critical(
            "Oracle configuration is missing (%s). Refusing to "
            "start: there is no fallback backend. Set the "
            "ORACLE_*_SECRET_OCID variables (OCI Vault, and check "
            "the instance is in the deutsch-bot dynamic group) or "
            "ORACLE_DB_USER, ORACLE_DB_PASSWORD, ORACLE_DB_DSN, "
            "plus ORACLE_WALLET_DIR, on the server and restart.",
            ", ".join(missing),
        )
        raise StorageConfigError(
            "missing Oracle configuration: " + ", ".join(missing)
        )
    logger.info("Storage backend: Oracle Autonomous Database.")
    return OracleStorage(**config)


def create_default_storage() -> StorageService:
    """Returns the Oracle storage backend."""
    return create_storage()


def create_access_service(storage: StorageService | None = None) -> AccessService:
    """Returns DB-backed access (free/paying/blocked per user).

    Pass the already-created storage so both share one
    connection pool; without it, storage is created from
    configuration.
    """
    if storage is None:
        storage = create_storage()
    return DbAccessService(storage)


def create_default_access_service(
    storage: StorageService | None = None,
) -> AccessService:
    """Returns DB-backed access for the Oracle backend."""
    return create_access_service(storage)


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
