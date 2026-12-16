"""
Telegram webhook support: receiving updates over HTTPS.

This is the bot's only update-delivery mechanism; long polling
was removed after the webhook cutover (2026-12-14).

The webhook endpoint is ``POST /telegram/webhook`` on the same
HTTP server (and port, default 6767) that serves the landing page
— see ``services/website.py``. TLS is terminated by the load
balancer; the backend receives plain HTTP. Port 8080 stays free
for certificate renewal (and a future Stripe webhook).

Security: Telegram sends the secret token configured in
``setWebhook`` back in the ``X-Telegram-Bot-Api-Secret-Token``
header of every update. The endpoint compares it (constant time)
against ``TELEGRAM_WEBHOOK_SECRET`` and rejects anything else
with 403, so only Telegram can inject updates. The secret value
itself lives only in the server environment (like
``TELEGRAM_TOKEN``) — never in this repository.

The webhook is registered with Telegram once and the
registration persists across restarts and deploys; re-register
only if the public URL, the secret or ``allowed_updates``
changes (``callback_query`` was added for the demo quiz's
inline-keyboard buttons: after deploying that, run the
``register`` CLI once or button taps are never delivered).
The helpers and
CLI below are operator tools for that; nothing here runs at
import or at bot startup. There is no polling fallback:
rollback from a bad deploy means redeploying the previous
version, not switching delivery mode.

CLI (run manually, reads
``TELEGRAM_TOKEN`` / ``TELEGRAM_WEBHOOK_SECRET`` /
``TELEGRAM_WEBHOOK_URL`` from the environment)::

    python -m services.telegram_webhook register
    python -m services.telegram_webhook info
    python -m services.telegram_webhook delete
"""
import argparse
import hmac
import json
import logging
import os
import re
import threading
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping

logger = logging.getLogger("deutsch_bot.telegram_webhook")

WEBHOOK_PATH = "/telegram/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
DEFAULT_WEBHOOK_URL = "https://144-24-237-80.sslip.io/telegram/webhook"
# The bot handles text messages plus inline-keyboard button
# taps (demo quiz), so Telegram must deliver both update kinds.
ALLOWED_UPDATES = ["message", "callback_query"]

_API_BASE = "https://api.telegram.org"
# Telegram requires the secret token to be 1-256 characters from
# A-Z, a-z, 0-9, "_" and "-".
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")

# http_post(url, payload_dict) -> parsed JSON response dict.
HttpPost = Callable[[str, dict], dict]
HttpGet = Callable[[str], dict]


class DuplicateUpdateGuard:
    """Remembers recently seen ``update_id`` values.

    Telegram retries webhook deliveries that do not answer 200
    quickly, and a retry must not run the handlers twice (a
    duplicated correction or exercise would be user-visible).
    In-memory only: after a restart Telegram may redeliver the
    last update once, which is acceptable. With two bot
    instances behind the load balancer this alone is not
    enough -- a retry can land on the other instance -- so
    production wraps it in :class:`DatabaseDuplicateGuard`.
    """

    def __init__(self, max_size: int = 1000) -> None:
        self._max_size = max_size
        self._order: deque[int] = deque()
        self._seen: set[int] = set()
        self._lock = threading.Lock()

    def is_duplicate(self, update_id: int) -> bool:
        """Records ``update_id``; True if it was already recorded."""
        with self._lock:
            if update_id in self._seen:
                return True
            self._seen.add(update_id)
            self._order.append(update_id)
            while len(self._order) > self._max_size:
                self._seen.discard(self._order.popleft())
            return False


class DatabaseDuplicateGuard:
    """Cross-instance dedupe backed by the ``processed_updates``
    table (migration 0015), with the in-memory guard in front.

    ``record_if_new(update_id)`` atomically inserts the id and
    returns True only for the first delivery across *all*
    instances; a duplicate insert returns False. The in-memory
    guard runs first so same-instance retries cost no DB query.
    If the DB is unreachable, log critically and rely on the
    in-memory guard alone -- never reject the delivery, which
    would only make Telegram retry harder. Processing stays in
    the webhook request: no queue, no polling.
    """

    def __init__(
        self,
        record_if_new: Callable[[int], bool],
        memory_guard: DuplicateUpdateGuard | None = None,
    ) -> None:
        self._record_if_new = record_if_new
        self._memory = (
            memory_guard if memory_guard is not None
            else DuplicateUpdateGuard()
        )

    def is_duplicate(self, update_id: int) -> bool:
        if self._memory.is_duplicate(update_id):
            return True
        try:
            return not self._record_if_new(update_id)
        except Exception:
            logger.critical(
                "Webhook dedupe DB insert failed for update_id %s; "
                "falling back to in-memory dedupe only. Check the "
                "processed_updates table / DB connection.",
                update_id, exc_info=True,
            )
            return False


class TelegramWebhook:
    """Framework-free webhook endpoint logic.

    ``dispatch`` receives the parsed update dict and hands it to
    the bot's normal update handling (in ``bot.py``:
    ``bot.process_new_updates`` in a thread, so the HTTP response
    is immediate). ``handle`` returns ``(status, body_bytes)``;
    the HTTP layer in ``services/website.py`` only adapts
    headers/body in and status/body out.
    """

    def __init__(
        self,
        secret: str,
        dispatch: Callable[[dict], None],
        guard: DuplicateUpdateGuard | None = None,
        rate_limiter=None,
    ) -> None:
        self._secret = secret
        self._dispatch = dispatch
        self._guard = guard if guard is not None else DuplicateUpdateGuard()
        # Optional per-chat bucket limiter (services/rate_limit.py):
        # checked after dedupe, before dispatch. None = no limiting
        # (tests, CLI helpers).
        self._rate_limiter = rate_limiter

    def handle(self, headers: Mapping, body: bytes) -> tuple[int, bytes]:
        """Validates and dispatches one webhook delivery."""
        if not self._secret:
            # Fail closed: an endpoint without a configured secret
            # must never accept updates.
            logger.error("Webhook called but TELEGRAM_WEBHOOK_SECRET is not set.")
            return 503, b'{"ok":false}'
        provided = headers.get(SECRET_HEADER) or ""
        if not hmac.compare_digest(provided, self._secret):
            logger.warning("Webhook delivery rejected: bad secret token.")
            return 403, b'{"ok":false}'
        try:
            update = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            logger.warning("Webhook delivery rejected: malformed JSON.")
            return 400, b'{"ok":false}'
        if not isinstance(update, dict):
            logger.warning("Webhook delivery rejected: update is not an object.")
            return 400, b'{"ok":false}'
        update_id = update.get("update_id")
        if isinstance(update_id, int) and self._guard.is_duplicate(update_id):
            logger.info("Duplicate webhook update_id %s ignored.", update_id)
            return 200, b'{"ok":true,"duplicate":true}'
        if (
            self._rate_limiter is not None
            and not self._rate_limiter.allow_update(update)
        ):
            # Silent drop (the limiter logged chat_id): answering
            # 200 stops Telegram retrying a throttled update.
            return 200, b'{"ok":true,"rate_limited":true}'
        try:
            self._dispatch(update)
        except Exception:
            # Answer 200 anyway: a handler bug must not make
            # Telegram retry the same update for hours. The error
            # is in the log.
            logger.exception("Failed to dispatch webhook update %s.", update_id)
        return 200, b'{"ok":true}'


def _validate_token_and_secret(token: str, secret: str | None = None) -> None:
    if not token:
        raise ValueError("TELEGRAM_TOKEN is not set")
    if secret is not None and not _SECRET_RE.match(secret or ""):
        raise ValueError(
            "TELEGRAM_WEBHOOK_SECRET must be 1-256 characters of "
            "A-Z, a-z, 0-9, '_' or '-'"
        )


def build_set_webhook_payload(
    url: str = DEFAULT_WEBHOOK_URL,
    secret: str = "",
    drop_pending_updates: bool = False,
    allowed_updates: list[str] | None = None,
) -> dict:
    """Builds the ``setWebhook`` request payload (no I/O)."""
    _validate_token_and_secret("unused", secret)
    if not url.startswith("https://"):
        raise ValueError("Webhook URL must be https:// (Telegram requirement)")
    return {
        "url": url,
        "secret_token": secret,
        "allowed_updates": list(allowed_updates or ALLOWED_UPDATES),
        "drop_pending_updates": drop_pending_updates,
    }


def _default_http_post(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _default_http_get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def register_webhook(
    token: str,
    secret: str,
    url: str = DEFAULT_WEBHOOK_URL,
    drop_pending_updates: bool = False,
    http_post: HttpPost | None = None,
) -> dict:
    """Calls ``setWebhook`` (initial registration / URL or secret change).

    The endpoint must already be reachable through the load
    balancer before this is called: Telegram starts delivering
    to it immediately.
    """
    _validate_token_and_secret(token, secret)
    payload = build_set_webhook_payload(
        url=url, secret=secret, drop_pending_updates=drop_pending_updates
    )
    post = http_post if http_post is not None else _default_http_post
    return post(f"{_API_BASE}/bot{token}/setWebhook", payload)


def delete_webhook(
    token: str,
    drop_pending_updates: bool = False,
    http_post: HttpPost | None = None,
) -> dict:
    """Calls ``deleteWebhook`` (operator use; stops all update delivery)."""
    _validate_token_and_secret(token)
    post = http_post if http_post is not None else _default_http_post
    return post(
        f"{_API_BASE}/bot{token}/deleteWebhook",
        {"drop_pending_updates": drop_pending_updates},
    )


def get_webhook_info(token: str, http_get: HttpGet | None = None) -> dict:
    """Calls ``getWebhookInfo`` to verify the registered webhook."""
    _validate_token_and_secret(token)
    get = http_get if http_get is not None else _default_http_get
    return get(f"{_API_BASE}/bot{token}/getWebhookInfo")


def main(argv: list[str] | None = None) -> int:
    """Manual operator CLI. Never invoked by the bot itself."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("action", choices=["register", "info", "delete"])
    parser.add_argument(
        "--drop-pending-updates",
        action="store_true",
        help="drop updates queued at Telegram (default: keep)",
    )
    args = parser.parse_args(argv)

    token = os.getenv("TELEGRAM_TOKEN", "")
    secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
    url = os.getenv("TELEGRAM_WEBHOOK_URL", DEFAULT_WEBHOOK_URL)
    try:
        if args.action == "register":
            result = register_webhook(
                token,
                secret,
                url=url,
                drop_pending_updates=args.drop_pending_updates,
            )
        elif args.action == "delete":
            result = delete_webhook(
                token, drop_pending_updates=args.drop_pending_updates
            )
        else:
            result = get_webhook_info(token)
    except ValueError as exc:
        print(f"error: {exc}")
        return 2
    # Telegram's response never contains the token or the secret.
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())


