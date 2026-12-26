"""
Configuration and settings management for the German learning bot.
"""
import os
import logging
import re
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from dotenv import load_dotenv
    # Load environment variables from .env file
    load_dotenv()
except ImportError:
    pass

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("deutsch_bot")

# Provisioned non-secret Oracle/Vault configuration on deutsch-ff.
# The bot's own .env is operator-owned, so the merge-ready values
# (backend switch, wallet directory, schema, Vault secret OCIDs --
# identifiers, not secrets) are provisioned in this separate file
# and read here as *fallback defaults only*: a value set in the
# real environment or in .env (load_dotenv above) always wins.
# Explicit environment/.env values always win over this file.
# The path can be overridden with DEUTSCH_VAULT_ENV_FILE; a
# missing/unreadable file is ignored (local development, tests).
DEFAULT_VAULT_ENV_FILE = "/var/lib/ocarun/deutsch-vault.env"

# Only these non-secret keys are honoured from the file; anything
# else (tokens, passwords) is ignored, so the file can never
# inject a secret or override unrelated settings.
_VAULT_ENV_KEYS = frozenset({
    "ORACLE_WALLET_DIR",
    "ORACLE_DB_SCHEMA",
    "ORACLE_POOL_MAX",
    "ORACLE_VAULT_REGION",
    "ORACLE_DB_USER_SECRET_OCID",
    "ORACLE_DB_PASSWORD_SECRET_OCID",
    "ORACLE_DB_DSN_SECRET_OCID",
    "ORACLE_WALLET_PASSWORD_SECRET_OCID",
})


def _parse_vault_env_file(path: str) -> dict:
    """Parse KEY=value lines from ``path``; {} if absent/unreadable.

    Plain text parsing only -- no shell, no variable expansion,
    no command execution. Blank lines and ``#`` comments are
    skipped, an optional ``export `` prefix and matching single
    or double quotes around the value are accepted, and only
    allowlisted non-secret keys are returned.
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return {}
    values = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in _VAULT_ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _load_vault_env_defaults() -> dict:
    path = os.getenv("DEUTSCH_VAULT_ENV_FILE", "").strip() \
        or DEFAULT_VAULT_ENV_FILE
    values = _parse_vault_env_file(path)
    if values:
        # Key names only; values are non-secret but stay unlogged.
        logger.info(
            "Loaded fallback defaults for %s from %s "
            "(environment/.env values take precedence).",
            ", ".join(sorted(values)), path,
        )
    return values


_VAULT_ENV_DEFAULTS = _load_vault_env_defaults()


def _env(name: str, default: str = "") -> str:
    """Explicit environment/.env value, else vault-file default."""
    value = os.getenv(name)
    if value is not None:
        return value
    return _VAULT_ENV_DEFAULTS.get(name, default)


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        value = _VAULT_ENV_DEFAULTS.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %d.", name, value, default)
        return default


def parse_time_of_day(value, default: tuple[int, int]) -> tuple[int, int]:
    """Parses an ``HH:MM`` time of day, falling back to ``default``.

    Accepts ``H:MM`` as well as ``HH:MM``. Anything else (empty,
    out of range, seconds, free text) logs a warning and returns
    the default, so a typo in the environment can never stop the
    scheduler from starting.
    """
    if value is None:
        return default
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(value))
    if match:
        hour, minute = int(match.group(1)), int(match.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return (hour, minute)
    logger.warning(
        "Invalid time of day %r; using default %02d:%02d.",
        value, default[0], default[1],
    )
    return default


def format_time_of_day(value: tuple[int, int]) -> str:
    """Formats an (hour, minute) tuple as ``HH:MM``."""
    return f"{value[0]:02d}:{value[1]:02d}"


def _env_time(name: str, default: tuple[int, int]) -> tuple[int, int]:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return parse_time_of_day(value, default)


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    normalised = value.strip().lower()
    if normalised in ("1", "true", "yes", "on"):
        return True
    if normalised in ("0", "false", "no", "off"):
        return False
    logger.warning(
        "Invalid %s=%r; using default %s.", name, value, default,
    )
    return default


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        parsed = float(value)
    except ValueError:
        logger.warning(
            "Invalid %s=%r; using default %s.", name, value, default,
        )
        return default
    if parsed <= 0:
        logger.warning(
            "%s=%s must be positive; using default %s.",
            name, value, default,
        )
        return default
    return parsed


def _env_bounded_int(
    name: str, default: int, minimum: int, maximum: int,
) -> int:
    value = _env_int(name, default)
    bounded = max(minimum, min(value, maximum))
    if bounded != value:
        logger.warning(
            "%s=%d out of range; clamped to %d "
            "(allowed %d-%d).", name, value, bounded, minimum, maximum,
        )
    return bounded


def _env_timezone() -> ZoneInfo:
    """Scheduler timezone: TIMEZONE env, default Europe/Zurich.

    Europe/Zurich and the previously hardcoded Europe/Rome share
    the same UTC offset and DST rules, so this changes the name,
    not the wall-clock behaviour. An unknown zone logs a warning
    and falls back to Europe/Zurich instead of crashing startup.
    """
    name = os.getenv("TIMEZONE", "").strip() or "Europe/Zurich"
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning(
            "Invalid TIMEZONE=%r; using Europe/Zurich.", name,
        )
        return ZoneInfo("Europe/Zurich")


def parse_api_keys(value: str) -> tuple:
    """Split a comma-separated API-key list into individual keys.

    ``GEN_API_KEY`` keeps its historical name and location
    (.env / Vault secret value); it may now hold several Gemini
    keys separated by commas -- a comma can never be part of a
    Gemini API key, so a single key parses to a one-item tuple
    unchanged. Whitespace around entries is ignored and empty
    entries (leading/trailing/doubled commas) are dropped.
    Order is preserved; duplicates are kept as given.
    """
    return tuple(
        part.strip() for part in (value or "").split(",")
        if part.strip()
    )


@dataclass(frozen=True)
class Settings:
    # Telegram
    telegram_token: str = os.getenv("TELEGRAM_TOKEN", "")
    telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "")
    telegram_allowed_chat_ids: frozenset = frozenset(
        cid.strip()
        for cid in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", os.getenv("TELEGRAM_CHAT_ID", "")).split(",")
        if cid.strip()
    )

    # Temporary admin-only /logs command (services/admin_logs.py):
    # only DB admins (roles table, value >= 9999) may request
    # recent (redacted) journald logs. Remove with the command
    # once the bot is stable.
    # LOG_SERVICE_NAME is the systemd unit whose journal is read.
    log_service_name: str = (
        os.getenv("LOG_SERVICE_NAME", "geminibot").strip() or "geminibot"
    )

    # Optional Telegram message-effect id for milestone messages
    # (streak milestones, perfect quiz). Effect ids are opaque
    # client strings that cannot be verified from here, so this
    # stays empty (plain messages) until the operator sets an id
    # they have seen work; a rejected effect falls back to plain.
    telegram_message_effect_id: str = os.getenv(
        "TELEGRAM_MESSAGE_EFFECT_ID", ""
    ).strip()

    # Telegram update delivery is webhook-only
    # (services/telegram_webhook.py); there is no polling mode
    # and no mode switch. Secret Telegram sends back in the
    # X-Telegram-Bot-Api-Secret-Token header. Required: without
    # it the webhook endpoint fails closed (503). Lives only in
    # the server environment, like the token.
    telegram_webhook_secret: str = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    telegram_webhook_url: str = os.getenv(
        "TELEGRAM_WEBHOOK_URL",
        "https://144-24-237-80.sslip.io/telegram/webhook",
    )

    # Storage is Oracle Autonomous Database only (no backend
    # switch, no fallback): missing Oracle configuration fails
    # closed at startup. See services.create_storage.

    # Oracle Autonomous Database (services/oracle_storage.py).
    # Dedicated app user (not ADMIN), wallet directory on the
    # server, DSN alias from the wallet tnsnames.ora
    # (e.g. deutschdb_tp). On the server the secret values are
    # fetched from OCI Vault at startup via instance principal
    # (services/vault_secrets.py) and kept in memory only: the
    # On deutsch-ff the non-secret config below plus the Vault
    # secret OCIDs (identifiers, not secrets) are provisioned in
    # DEFAULT_VAULT_ENV_FILE and read as fallback defaults (see
    # _load_vault_env_defaults), so .env needs no edit; explicit
    # environment/.env values still win. The explicit
    # ORACLE_DB_* values remain as the fallback when Vault is
    # unconfigured/unreachable, e.g. for local development.
    # Never commit real secret values to the repository.
    oracle_db_user: str = os.getenv("ORACLE_DB_USER", "")
    oracle_db_password: str = os.getenv("ORACLE_DB_PASSWORD", "")
    oracle_db_dsn: str = os.getenv("ORACLE_DB_DSN", "")
    oracle_wallet_dir: str = _env("ORACLE_WALLET_DIR", "")
    oracle_wallet_password: str = os.getenv("ORACLE_WALLET_PASSWORD", "")
    # Schema owning the Deutsch tables. They live in ADMIN while
    # the bot connects as deutsch_app (CREATE SESSION + DML on
    # the ADMIN tables), so each pooled connection runs ALTER
    # SESSION SET CURRENT_SCHEMA=<this> (services/oracle_storage.py).
    # Non-secret: safe in .env, never fetched from Vault.
    oracle_db_schema: str = (
        _env("ORACLE_DB_SCHEMA", "ADMIN").strip().upper() or "ADMIN"
    )
    # Free-tier DB allows 30 sessions; pool is capped at 12 in code.
    oracle_pool_max: int = _env_int("ORACLE_POOL_MAX", 10)
    # OCI Vault secret OCIDs for the values above (identifiers,
    # not secrets; provisioned in the vault env file, or .env). When set, the value is fetched
    # from Vault at startup and overrides the explicit env value.
    oracle_db_user_secret_ocid: str = _env("ORACLE_DB_USER_SECRET_OCID", "")
    oracle_db_password_secret_ocid: str = _env("ORACLE_DB_PASSWORD_SECRET_OCID", "")
    oracle_db_dsn_secret_ocid: str = _env("ORACLE_DB_DSN_SECRET_OCID", "")
    oracle_wallet_password_secret_ocid: str = _env("ORACLE_WALLET_PASSWORD_SECRET_OCID", "")

    # Google GenAI. GEN_API_KEY may hold ONE key (historical
    # form) or several keys separated by commas, e.g.
    # GEN_API_KEY=key1,key2,key3 -- same variable in .env / the
    # Vault secret value, no other change needed to add keys.
    # services/gemini.py round-robins over gen_api_keys.
    gen_api_key: str = os.getenv("GEN_API_KEY", "")

    @property
    def gen_api_keys(self) -> tuple:
        """Individual Gemini keys parsed from GEN_API_KEY."""
        return parse_api_keys(self.gen_api_key)

    # Payments (services/payment.py)
    # PAYMENT_PROVIDER selects the implementation: "fake" (default,
    # a fake example.com link, no real money) or "stripe" (opt-in
    # only — see services/payment.py, a webhook endpoint is needed
    # before Stripe can mark a chat as paying).
    payment_provider: str = os.getenv("PAYMENT_PROVIDER", "fake").strip().lower()
    fake_payment_url: str = os.getenv(
        "FAKE_PAYMENT_URL", "https://example.com/pay/deutsch-monthly"
    )
    stripe_api_key: str = os.getenv("STRIPE_API_KEY", "")
    stripe_price_id: str = os.getenv("STRIPE_PRICE_ID", "")
    stripe_success_url: str = os.getenv("STRIPE_SUCCESS_URL", "")
    stripe_cancel_url: str = os.getenv("STRIPE_CANCEL_URL", "")

    # Website payments (services/web_payments.py): Telegram Login
    # (OIDC) + Stripe Checkout on the website only -- the bot
    # never mentions payment. All empty by default = endpoints
    # answer 503 and nothing is charged (fail closed). Setup
    # steps are in README.md ("Website payments").
    website_base_url: str = os.getenv("WEBSITE_BASE_URL", "").strip()
    session_secret: str = os.getenv("SESSION_SECRET", "")
    telegram_oidc_client_id: str = os.getenv(
        "TELEGRAM_OIDC_CLIENT_ID", "").strip()
    telegram_oidc_client_secret: str = os.getenv(
        "TELEGRAM_OIDC_CLIENT_SECRET", "")
    stripe_secret_key: str = (
        os.getenv("STRIPE_SECRET_KEY", "") or stripe_api_key)
    stripe_webhook_secret: str = os.getenv("STRIPE_WEBHOOK_SECRET", "")
    # Optional pre-created Stripe prices; empty = inline CHF
    # 7.99 / 14.99 monthly price_data at checkout time.
    stripe_price_low_id: str = os.getenv("STRIPE_PRICE_LOW_ID", "").strip()
    stripe_price_high_id: str = os.getenv(
        "STRIPE_PRICE_HIGH_ID", "").strip()

    # Lesson media (services/lesson_media.py): public base URL
    # of the OCI Object Storage bucket holding
    # <level>/<slug>/audio.mp3 and <level>/<slug>/scenetta.mp4.
    # The bucket is public-read (no listing), so the URL is not
    # a secret and defaults in code like the webhook URL above;
    # LESSON_MEDIA_BASE_URL overrides it (set empty to disable:
    # media buttons answer "non ancora disponibile").
    lesson_media_base_url: str = os.getenv(
        "LESSON_MEDIA_BASE_URL",
        "https://objectstorage.eu-zurich-1.oraclecloud.com/n/"
        "zrufax7wpdup/b/deutsch-lesson-media/o",
    ).strip()

    # Landing-page website + Telegram webhook endpoint
    # (services/website.py), served by the bot process itself.
    # The server always runs: it carries POST /telegram/webhook,
    # the only way updates arrive. WEBSITE_PORT defaults to
    # 6767, the load-balancer backend/health-check port.
    website_port: int = _env_int("WEBSITE_PORT", 6767)

    # Per-chat token-bucket rate limiting (services/rate_limit.py),
    # checked in the webhook handler after dedupe, before dispatch.
    # Messages: burst 5, refill 1 token / 3s. Inline-button
    # callbacks get their own generous bucket (burst 20, refill
    # 1 / 0.5s) so flashcard flipping is never throttled. Over
    # limit = silent drop + log line, no Telegram reply.
    rate_limit_burst: float = _env_float("RATE_LIMIT_BURST", 5)
    rate_limit_refill_seconds: float = _env_float(
        "RATE_LIMIT_REFILL_SECONDS", 3.0,
    )
    rate_limit_callback_burst: float = _env_float(
        "RATE_LIMIT_CALLBACK_BURST", 20,
    )
    rate_limit_callback_refill_seconds: float = _env_float(
        "RATE_LIMIT_CALLBACK_REFILL_SECONDS", 0.5,
    )

    # Application settings. The scheduler and all daily-run date
    # logic use this timezone (TIMEZONE env, default
    # Europe/Zurich; previously hardcoded Europe/Rome, same
    # offset/DST).
    timezone: ZoneInfo = _env_timezone()

    # Morning send: the sent_daily sweeper fans out over all
    # eligible users. Each user's
    # next exercise is generated asynchronously after they
    # reply/consume and stored in next_exercise -- there is no
    # 04:00 pre-generation job anymore. PREGEN_CHUNK_SIZE keeps
    # its env name; the sent_daily sweeper no longer chunks.
    morning_time: tuple = _env_time("MORNING_TIME", (7, 0))
    pregen_chunk_size: int = _env_bounded_int(
        "PREGEN_CHUNK_SIZE", 50, 1, 500,
    )

    # LLM Models Fallback List
    gemini_models: tuple = (
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    )
    gemini_timeout_seconds: int = 60
    gemini_max_retries_per_model: int = 2


settings = Settings()
