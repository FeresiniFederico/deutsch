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


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() not in ("0", "false", "no", "off", "")


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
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

    # Telegram update delivery (services/telegram_webhook.py).
    # TELEGRAM_UPDATE_MODE is "polling" (default) or "webhook".
    # The default stays polling on purpose: merging/deploying the
    # webhook code must not change behaviour before the cutover
    # (firewall, load-balancer routing, then setWebhook last).
    # Flip it to "webhook" in the server environment at cutover;
    # a later change can flip the default once webhooks are proven.
    telegram_update_mode: str = os.getenv(
        "TELEGRAM_UPDATE_MODE", "polling"
    ).strip().lower()
    # Secret Telegram sends back in the
    # X-Telegram-Bot-Api-Secret-Token header. Required in webhook
    # mode; lives only in the server environment, like the token.
    telegram_webhook_secret: str = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    telegram_webhook_url: str = os.getenv(
        "TELEGRAM_WEBHOOK_URL",
        "https://144-24-237-80.sslip.io/telegram/webhook",
    )

    # Google Sheets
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

    # Landing-page website (services/website.py), served by the
    # bot process itself. WEBSITE_ENABLED=false disables it;
    # WEBSITE_PORT defaults to 6767, the load-balancer
    # backend/health-check port used for the website. In webhook
    # mode the Telegram endpoint shares this server/port, so the
    # server runs even if WEBSITE_ENABLED=false (the page itself
    # is then still served; only polling mode honours the flag).
    website_enabled: bool = _env_bool("WEBSITE_ENABLED", True)
    website_port: int = _env_int("WEBSITE_PORT", 6767)

    # Application settings
    timezone: ZoneInfo = ZoneInfo("Europe/Rome")

    # Sheet Cell Coordinates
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
