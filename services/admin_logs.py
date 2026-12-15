"""
Temporary admin-only ``/logs`` command: journald logs in Telegram.

Operator convenience so debugging does not require SSH. Only
chats whose DB role value reaches admin (``roles`` table,
migration 0008: user=100, admin=9999) may call it; everyone
else gets silence, so the command does not reveal itself.
Authorization fails closed: a missing role provider or a DB
error denies the request. Redaction still applies before
anything is sent. A per-chat cooldown and a small global
concurrency cap keep it from being hammered. It is not listed
in the public help.

This is deliberately temporary surface area and MUST be removed
once the bot is stable (see README, "Temporary /logs command").

Fast path: ``bot.dispatch_webhook_update`` checks
``try_handle_admin_update`` *before* handing the update to
TeleBot's handler pool, in its own thread. A stuck handler
(Gemini/DB) therefore cannot block ``/logs`` -- the whole point
of the command. The normal handler in ``handlers/telegram.py``
also routes ``/logs`` here as a fallback for any other delivery
path; the webhook fast path consumes it first, so it never runs
twice.

Security notes:

- The webhook secret is validated before this code ever sees an
  update (services/telegram_webhook.py), so only Telegram can
  trigger it, and the DB role check then limits it to admins.
  Sheets rollback has no roles (value 0): /logs is disabled.
- ``journalctl`` is executed without a shell, with a fixed
  argument list; the only user input is the line count, parsed
  as an integer and clamped to 1..500.
"""
import html
import io
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable

logger = logging.getLogger("deutsch_bot.admin_logs")

DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 500
JOURNALCTL_TIMEOUT_SECONDS = 10
# Above this size the logs go as a .txt document instead of
# several <pre> messages.
DOCUMENT_THRESHOLD_CHARS = 12000
# Raw log characters per <pre> message; with the tags and HTML
# escaping this stays under Telegram's 4096-char message limit.
CHUNK_CHARS = 3500
# Minimum DB role value allowed to use /logs (roles table:
# user=100, admin=9999). Kept in sync with
# services.storage.ADMIN_ROLE_VALUE.
ADMIN_ROLE_VALUE = 9999
# Abuse guards:
# one /logs per chat per cooldown, and at most this many log
# fetches in flight across all chats.
LOGS_COOLDOWN_SECONDS = 10
LOGS_MAX_CONCURRENT = 2

_LOGS_COMMAND_RE = re.compile(
    r"^/logs(?:@[A-Za-z0-9_]+)?(?:\s+(\d+))?\s*$", re.IGNORECASE
)

# --- Redaction patterns -------------------------------------------
# Telegram bot token: <bot_id>:<35-ish chars>
_TELEGRAM_TOKEN_RE = re.compile(r"(?<![0-9])\d{6,}:[A-Za-z0-9_-]{30,}\b")
# OCIDs are identifiers, not secrets; protected from the generic
# long-token masking below so logs stay debuggable.
_OCID_RE = re.compile(r"ocid1\.[A-Za-z0-9_.-]+")
# Authorization: Bearer/Basic <value>
_AUTHORIZATION_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)\S+"
)
# KEY=value / KEY: value where KEY looks secret-bearing.
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:password|passwd|secret|token|api[_-]?key|"
    r"private[_-]?key|credential)[A-Za-z0-9_]*\s*[:=]\s*)"
    r"(\"[^\"]*\"|'[^']*'|\S+)"
)
# JSON style: "password": "value"
_SECRET_JSON_RE = re.compile(
    r"(?i)(\"[A-Za-z0-9_]*(?:password|passwd|secret|token|api[_-]?key|"
    r"private[_-]?key|credential)[A-Za-z0-9_]*\"\s*:\s*)\"[^\"]*\""
)
# Credentials embedded in URLs: scheme://user:password@host
_URL_CREDENTIAL_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)[^/\s@]+(@)")
# Long hex strings (keys, hashes used as credentials, session ids).
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")
# Long base64/base64url-ish tokens. OCIDs are identifiers, not
# secrets, and are useful in logs, so they are left alone.
_LONG_TOKEN_RE = re.compile(r"\b[A-Za-z0-9+/_-]{40,}={0,2}\b")


class LogsRateLimiter:
    """Per-chat cooldown + global concurrency cap for /logs.

    ``acquire`` returns ``(True, 0)`` and reserves a slot (the
    caller must ``release`` it), or ``(False, wait_seconds)``
    when the chat is cooling down or all slots are busy.
    """

    def __init__(self, cooldown_seconds=LOGS_COOLDOWN_SECONDS,
                 max_concurrent=LOGS_MAX_CONCURRENT):
        self.cooldown_seconds = cooldown_seconds
        self.max_concurrent = max_concurrent
        self._lock = threading.Lock()
        self._last_by_chat: dict[str, float] = {}
        self._active = 0

    def acquire(self, chat_id, now: float | None = None):
        if now is None:
            now = time.monotonic()
        key = str(chat_id)
        with self._lock:
            last = self._last_by_chat.get(key)
            if last is not None:
                wait = self.cooldown_seconds - (now - last)
                if wait > 0:
                    return False, wait
            if self._active >= self.max_concurrent:
                return False, float(self.cooldown_seconds)
            self._active += 1
            self._last_by_chat[key] = now
            # Prune stale entries so the dict cannot grow forever.
            if len(self._last_by_chat) > 1000:
                cutoff = now - self.cooldown_seconds
                self._last_by_chat = {
                    k: v for k, v in self._last_by_chat.items()
                    if v > cutoff
                }
            return True, 0.0

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)


# Shared by the webhook fast path and the handler fallback so
# cooldown/concurrency apply across both delivery paths.
DEFAULT_RATE_LIMITER = LogsRateLimiter()


def parse_logs_command(text: str | None) -> int | None:
    """Line count for a ``/logs [n]`` message, else None.

    Default 100, clamped to 1..500. Anything that is not exactly
    ``/logs`` with an optional integer argument is not the
    command (so "/logs please" falls through to normal handling).
    """
    if not text:
        return None
    match = _LOGS_COMMAND_RE.match(text.strip())
    if not match:
        return None
    if match.group(1) is None:
        return DEFAULT_LOG_LINES
    return max(1, min(MAX_LOG_LINES, int(match.group(1))))


def redact_logs(text: str, known_secrets: Iterable[str] = ()) -> str:
    """Masks secret values and secret-looking patterns in log text."""
    redacted = text or ""
    # Exact known values first (longest first so a value that is a
    # substring of another cannot leave a partial remainder).
    secrets = sorted(
        {str(s) for s in known_secrets if s and len(str(s)) >= 6},
        key=len,
        reverse=True,
    )
    for secret in secrets:
        redacted = redacted.replace(secret, "[REDACTED]")
    ocids: list[str] = []

    def _protect_ocid(match: re.Match) -> str:
        ocids.append(match.group(0))
        return f"\x00OCID{len(ocids) - 1}\x00"

    redacted = _OCID_RE.sub(_protect_ocid, redacted)
    redacted = _TELEGRAM_TOKEN_RE.sub("[REDACTED_TELEGRAM_TOKEN]", redacted)
    redacted = _AUTHORIZATION_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _SECRET_JSON_RE.sub(r'\1"[REDACTED]"', redacted)
    redacted = _SECRET_ASSIGNMENT_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _URL_CREDENTIAL_RE.sub(r"\1[REDACTED]\2", redacted)
    redacted = _LONG_HEX_RE.sub("[REDACTED]", redacted)

    def _mask_long_token(match: re.Match) -> str:
        token = match.group(0)
        if token.startswith("ocid1."):
            return token
        # Only mask tokens that mix letters and digits; plain
        # long words/paths in log lines stay readable.
        if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
            return "[REDACTED]"
        return token

    redacted = _LONG_TOKEN_RE.sub(_mask_long_token, redacted)
    for index, ocid in enumerate(ocids):
        redacted = redacted.replace(f"\x00OCID{index}\x00", ocid)
    return redacted


class LogsError(RuntimeError):
    """journalctl could not be read; message is operator-facing."""


def fetch_logs(
    lines: int,
    service_name: str = "geminibot",
    runner: Callable = subprocess.run,
) -> str:
    """Last ``lines`` journal lines for the bot service.

    No shell, fixed argv, 10s timeout. Raises LogsError with a
    short summary (never the full stderr) on failure.
    """
    lines = max(1, min(MAX_LOG_LINES, int(lines)))
    command = [
        "journalctl",
        "-u", service_name,
        "-n", str(lines),
        "--no-pager",
        "-o", "short-iso",
    ]
    try:
        result = runner(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=JOURNALCTL_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError as exc:
        raise LogsError("journalctl not found on this host.") from exc
    except subprocess.TimeoutExpired as exc:
        raise LogsError(
            f"journalctl timed out after {JOURNALCTL_TIMEOUT_SECONDS}s."
        ) from exc
    if result.returncode != 0:
        stderr = (result.stderr or "").strip().splitlines()
        summary = stderr[-1][:300] if stderr else f"exit code {result.returncode}"
        raise LogsError(f"journalctl failed: {summary}")
    return result.stdout or ""


def chunk_log_text(text: str, chunk_chars: int = CHUNK_CHARS) -> list[str]:
    """Splits log text into <=chunk_chars pieces on line boundaries."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > chunk_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:chunk_chars])
            line = line[chunk_chars:]
        if len(current) + len(line) > chunk_chars and current:
            chunks.append(current)
            current = ""
        current += line
    if current or not chunks:
        chunks.append(current)
    return chunks


def send_logs(bot, chat_id, text: str) -> None:
    """Sends redacted logs as <pre> chunks, or a .txt document if long."""
    if len(text) > DOCUMENT_THRESHOLD_CHARS:
        buffer = io.BytesIO(text.encode("utf-8"))
        buffer.name = "geminibot-logs.txt"
        bot.send_document(
            chat_id,
            buffer,
            caption=f"📜 Ultime righe di log ({len(text.splitlines())} righe)",
        )
        return
    for chunk in chunk_log_text(text):
        bot.send_message(
            chat_id,
            f"<pre>{html.escape(chunk)}</pre>",
            parse_mode="HTML",
        )


def handle_logs_command(
    bot,
    chat_id,
    text: str | None,
    service_name: str = "geminibot",
    runner: Callable = subprocess.run,
    known_secrets: Iterable[str] = (),
    rate_limiter: LogsRateLimiter | None = None,
    clock: Callable[[], float] = time.monotonic,
    role_value_provider: Callable[[object], int] | None = None,
) -> bool:
    """Handles ``/logs [n]``; True if the message was consumed.

    Admin-only: ``role_value_provider(chat_id)`` must return a
    DB role value >= ADMIN_ROLE_VALUE (9999). Denial is silent
    (consumed, no reply) and fail-closed: no provider or a
    provider exception (e.g. DB error) denies. Redaction always
    applies. Throttled admins get a brief wait message.
    """
    lines = parse_logs_command(text)
    if lines is None:
        return False
    try:
        role_value = (
            int(role_value_provider(chat_id))
            if role_value_provider is not None else 0
        )
    except Exception:
        logger.exception(
            "/logs role check failed for chat %s; denying.", chat_id
        )
        return True
    if role_value < ADMIN_ROLE_VALUE:
        logger.info(
            "/logs denied for chat %s (role value %s).",
            chat_id, role_value,
        )
        return True
    limiter = rate_limiter if rate_limiter is not None else LogsRateLimiter()
    allowed, wait = limiter.acquire(chat_id, now=clock())
    if not allowed:
        bot.send_message(
            chat_id,
            f"\u23f3 Troppi /logs: riprova tra {max(1, int(wait + 0.999))} secondi.",
        )
        return True
    try:
        try:
            raw = fetch_logs(lines, service_name=service_name, runner=runner)
        except LogsError as exc:
            logger.error("/logs failed for chat %s: %s", chat_id, exc)
            bot.send_message(
                chat_id,
                f"\u26a0\ufe0f Impossibile leggere i log: {exc}\n\n"
                "Se \u00e8 un problema di permessi, l'utente del servizio "
                "deve poter leggere il journal:\n"
                "sudo usermod -aG systemd-journal ubuntu\n"
                "sudo systemctl restart geminibot",
            )
            return True
        if not raw.strip():
            bot.send_message(chat_id, "\U0001f4dc Nessuna riga di log disponibile.")
            return True
        send_logs(bot, chat_id, redact_logs(raw, known_secrets))
        return True
    finally:
        limiter.release()


def try_handle_admin_update(
    bot,
    update: dict,
    service_name: str = "geminibot",
    runner: Callable = subprocess.run,
    known_secrets: Iterable[str] = (),
    rate_limiter: LogsRateLimiter | None = None,
    clock: Callable[[], float] = time.monotonic,
    role_value_provider: Callable[[object], int] | None = None,
) -> bool:
    """Webhook fast path: consume ``/logs`` before normal dispatch.

    Returns True when the update was a /logs command, so the
    caller must not dispatch it to the TeleBot handler pool.
    Runs in the caller's thread; bot.py calls it in a dedicated
    daemon thread so a stuck handler pool cannot block it.
    Admin role check happens inside handle_logs_command.
    """
    if not isinstance(update, dict):
        return False
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    text = message.get("text")
    if chat_id is None or parse_logs_command(text) is None:
        return False
    return handle_logs_command(
        bot,
        chat_id,
        text,
        service_name=service_name,
        runner=runner,
        known_secrets=known_secrets,
        rate_limiter=(
            rate_limiter if rate_limiter is not None
            else DEFAULT_RATE_LIMITER
        ),
        clock=clock,
        role_value_provider=role_value_provider,
    )
