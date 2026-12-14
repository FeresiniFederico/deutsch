"""
Configuration and settings management for the German learning bot.
"""
import os
import logging
from dataclasses import dataclass
from zoneinfo import ZoneInfo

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
# In particular STORAGE_BACKEND=sheets in .env overrides the
# STORAGE_BACKEND=oracle in this file, which is the rollback.
# The path can be overridden with DEUTSCH_VAULT_ENV_FILE; a
# missing/unreadable file is ignored (local development, tests).
DEFAULT_VAULT_ENV_FILE = "/var/lib/ocarun/deutsch-vault.env"

# Only these non-secret keys are honoured from the file; anything
# else (tokens, passwords) is ignored, so the file can never
# inject a secret or override unrelated settings.
_VAULT_ENV_KEYS = frozenset({
    "STORAGE_BACKEND",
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

    # Temporary open /logs command (services/admin_logs.py):
    # any chat may request recent (redacted) journald logs while
    # debugging; there is deliberately no allowlist for now.
    # Remove with the command once the bot is stable.
    # LOG_SERVICE_NAME is the systemd unit whose journal is read.
    log_service_name: str = (
        os.getenv("LOG_SERVICE_NAME", "geminibot").strip() or "geminibot"
    )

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

    # Storage backend: "oracle" (default, multi-user Oracle
    # Autonomous Database) or "sheets" (Google Sheets, the
    # single-learner rollback). Set STORAGE_BACKEND=sheets in the
    # server environment and restart to switch back. If Oracle is
    # selected but its configuration below is absent, the bot logs
    # critically and falls back to Sheets, so deploying before the
    # server is configured cannot take the bot down; if the
    # configuration is present, Oracle errors surface in the logs
    # and the manual switch above is the rollback.
    storage_backend: str = _env("STORAGE_BACKEND", "oracle").strip().lower()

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
    # Free-tier DB allows 30 sessions; pool is capped at 20 in code.
    oracle_pool_max: int = _env_int("ORACLE_POOL_MAX", 10)
    # OCI Vault secret OCIDs for the values above (identifiers,
    # not secrets; provisioned in the vault env file, or .env). When set, the value is fetched
    # from Vault at startup and overrides the explicit env value.
    oracle_db_user_secret_ocid: str = _env("ORACLE_DB_USER_SECRET_OCID", "")
    oracle_db_password_secret_ocid: str = _env("ORACLE_DB_PASSWORD_SECRET_OCID", "")
    oracle_db_dsn_secret_ocid: str = _env("ORACLE_DB_DSN_SECRET_OCID", "")
    oracle_wallet_password_secret_ocid: str = _env("ORACLE_WALLET_PASSWORD_SECRET_OCID", "")

    # CEFR level used to frame AI prompts when the backend has
    # no per-user level (Sheets rollback). Oracle reads the level
    # from users.level_code instead. Invalid values read as A1
    # (prompts.templates.Prompts.normalise_level).
    default_level: str = os.getenv("DEFAULT_LEVEL", "A1").strip().upper() or "A1"

    # Google Sheets (rollback backend)
    spreadsheet_name: str = os.getenv("SPREADSHEET_NAME", "")
    sheet_tab_name: str = os.getenv("SHEET_TAB_NAME", "")
    cred_file: str = os.getenv("CRED_FILE", "")

    # Google GenAI
    gen_api_key: str = os.getenv("GEN_API_KEY", "")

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

    # Landing-page website + Telegram webhook endpoint
    # (services/website.py), served by the bot process itself.
    # The server always runs: it carries POST /telegram/webhook,
    # the only way updates arrive. WEBSITE_PORT defaults to
    # 6767, the load-balancer backend/health-check port.
    website_port: int = _env_int("WEBSITE_PORT", 6767)

    # Application settings
    timezone: ZoneInfo = ZoneInfo("Europe/Rome")

    # Sheet Cell Coordinates (Sheets rollback backend)
    cell_context: str = "A10"   # Vocabulary, grammar, learning summary
    cell_exercise: str = "Z10"  # Daily exercise text
    cell_streak: str = "E10"    # Streak data, as JSON {"streak": n, "max_streak": n}
    cell_last_run: str = "F10"  # Last daily exercise run date (YYYY-MM-DD)
    cell_conversation_history: str = "J10"  # Conversation-mode history, JSON list (last 7 messages)
    cell_conversation_status: str = "K10"  # Conversation-mode status ("CONVERSATION" or empty)

    # LLM Models Fallback List
    gemini_models: tuple = (
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.5-flash-lite",
    )
    gemini_timeout_seconds: int = 60
    gemini_max_retries_per_model: int = 2

    # Task settings
    morning_task_max_retries: int = 5
    morning_task_retry_delay_seconds: int = 300  # 5 minutes


settings = Settings()
