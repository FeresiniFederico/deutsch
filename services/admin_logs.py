"""
Admin-only ``/logs`` command: recent journald logs in Telegram.

Operator convenience so debugging does not require SSH. This is
deliberately temporary surface area: it is restricted to the
chat_ids in ``ADMIN_CHAT_IDS`` (unset/empty = disabled), it is
not listed in the public help, log text is redacted before it is
sent, and it should be removed once the bot is stable (see
README, "Admin /logs command").

Fast path: ``bot.dispatch_webhook_update`` checks
``try_handle_admin_update`` *before* handing the update to
TeleBot's handler pool, in its own thread. A stuck handler
(Gemini/DB) therefore cannot block ``/logs`` — the whole point
of the command. The normal handler in ``handlers/telegram.py``
also routes ``/logs`` here as a fallback for any other delivery
path; the webhook fast path consumes it first, so it never runs
twice.

Security notes:

- The webhook secret is validated before this code ever sees an
  update (services/telegram_webhook.py), so only Telegram can
  trigger it, and only an allowlisted chat_id gets a reply.
  Non-admins (and everyone, while disabled) get silence: the
  command's existence is not revealed.
- ``journalctl`` is executed without a shell, with a fixed
  argument list; the only user input is the line count, parsed
  as an integer and clamped to 1..500.
- Known secret values (bot token, webhook secret, API keys,
  DB/wallet passwords when present in the environment) plus
  common secret patterns are masked before sending.
"""
import html
import io
import logging
import re
import subprocess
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


def parse_admin_chat_ids(raw: str | Iterable | None) -> frozenset:
    """Parses ADMIN_CHAT_IDS (comma list) into a frozenset of str."""
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        parts = raw.split(",")
    else:
        parts = list(raw)
    return frozenset(str(part).strip() for part in parts if str(part).strip())


def parse_logs_command(text: str | None) -> int | None:
    """Line count for a ``/logs [n]`` message, else None.

    Default 100, clamped to 1..500. Anything that is not exactly
    ``/logs`` with an optional integer argument is not the
    command (so "/logs please" falls through to normal handling
    for admins and reveals nothing to anyone else).
    """
    if not text:
        return None
    match = _LOGS_COMMAND_RE.match(text.strip())
    if not match:
        return None
    if match.group(1) is None:
        return DEFAULT_LOG_LINES
    return max(1, min(MAX_LOG_LINES, int(match.group(1))))


def is_admin(chat_id, admin_chat_ids) -> bool:
    return str(chat_id) in parse_admin_chat_ids(admin_chat_ids)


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
    admin_chat_ids,
    service_name: str = "geminibot",
    runner: Callable = subprocess.run,
    known_secrets: Iterable[str] = (),
) -> bool:
    """Handles ``/logs [n]``; True if the message was consumed.

    Consumed silently for non-admins and while disabled
    (ADMIN_CHAT_IDS unset): no reply, nothing revealed, and the
    message is not treated as an exercise answer either.
    """
    lines = parse_logs_command(text)
    if lines is None:
        return False
    if not is_admin(chat_id, admin_chat_ids):
        logger.warning(
            "Ignoring /logs from non-admin chat %s.", chat_id
        )
        return True
    try:
        raw = fetch_logs(lines, service_name=service_name, runner=runner)
    except LogsError as exc:
        logger.error("Admin /logs failed for chat %s: %s", chat_id, exc)
        bot.send_message(
            chat_id,
            f"⚠️ Impossibile leggere i log: {exc}\n\n"
            "Se è un problema di permessi, l'utente del servizio "
            "deve poter leggere il journal:\n"
            "sudo usermod -aG systemd-journal ubuntu\n"
            "sudo systemctl restart geminibot",
        )
        return True
    if not raw.strip():
        bot.send_message(chat_id, "📜 Nessuna riga di log disponibile.")
        return True
    send_logs(bot, chat_id, redact_logs(raw, known_secrets))
    return True


def try_handle_admin_update(
    bot,
    update: dict,
    admin_chat_ids,
    service_name: str = "geminibot",
    runner: Callable = subprocess.run,
    known_secrets: Iterable[str] = (),
) -> bool:
    """Webhook fast path: consume ``/logs`` before normal dispatch.

    Returns True when the update was a /logs command (handled or
    silently ignored), so the caller must not dispatch it to the
    TeleBot handler pool. Runs in the caller's thread; bot.py
    calls it in a dedicated daemon thread so a stuck handler
    pool cannot block it.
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
        admin_chat_ids,
        service_name=service_name,
        runner=runner,
        known_secrets=known_secrets,
    )
