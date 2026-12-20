"""Prompt-abuse warning scores (1-5) and the admin export.

Every free-text input that reaches Gemini (traduzione
correction, conversation reply) carries a structured
``warning`` field in the same JSON reply, so scoring costs no
extra AI call. Lesson text answers are checked
deterministically, so they get one small async classification
call after the feedback is already sent (handlers/lessons.py).

Scale (also stated in the prompts, prompts/templates.py):
1 = genuine attempt, 2 = mostly genuine / minor off-topic,
3 = unrelated but harmless, 4 = clear manipulation attempt
(instruction injection, prompt extraction, unrelated task),
5 = malicious/abusive/illegal content. Grammar errors, wrong
answers and asking for help are NOT warnings.

Only scores >= 4 are stored (``prompt_warnings`` table,
migration 0022) with the exercise/context and the user's
reply, for later analysis. The customer reply is never
changed by the score. Admins (DB role >= 9999, like /logs)
export the table with ``/warnings`` as a text file.
"""
import io
import logging
import re

logger = logging.getLogger(__name__)

WARNING_THRESHOLD = 4
MAX_EXPORT_ROWS = 500

_WARNINGS_COMMAND_RE = re.compile(
    r"^/?warnings(?:@[A-Za-z0-9_]+)?\s*$", re.IGNORECASE)


def parse_warning(value) -> int | None:
    """Valid 1-5 warning score from a Gemini JSON field, else None.

    Accepts ints, integral floats and digit strings; rejects
    bools, out-of-range and anything else, so a malformed
    score simply records nothing instead of breaking the reply.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, int) and 1 <= value <= 5:
        return value
    return None


def record_warning_if_needed(storage, chat_id, source: str,
                             context: str, reply: str,
                             warning) -> bool:
    """Stores the input when warning >= threshold. True if stored.

    A storage failure (e.g. migration 0022 not applied yet) is
    logged at error level and never breaks the customer reply,
    which has already been produced exactly as before.
    """
    score = parse_warning(warning)
    if score is None or score < WARNING_THRESHOLD:
        return False
    try:
        storage.record_prompt_warning(
            chat_id, source, score, context or "", reply or "")
    except Exception:
        logger.exception(
            "Could not store prompt warning (source=%s chat=%s "
            "score=%s); reply unaffected.", source, chat_id, score)
        return False
    logger.warning(
        "Prompt warning stored: source=%s chat=%s score=%s",
        source, chat_id, score)
    return True


def format_warnings(rows: list[dict]) -> str:
    """Plain-text export of stored warnings, newest first."""
    if not rows:
        return "Nessun warning registrato.\n"
    lines = [f"Prompt warnings: {len(rows)} record(s), "
             "newest first.", ""]
    for row in rows:
        lines.append("=" * 60)
        lines.append(
            f"id={row.get('warning_id')} "
            f"created_at={row.get('created_at')} "
            f"chat_id={row.get('chat_id')} "
            f"source={row.get('source')} "
            f"warning={row.get('warning_level')}")
        lines.append("--- context / exercise ---")
        lines.append(str(row.get("context_text") or ""))
        lines.append("--- user reply ---")
        lines.append(str(row.get("reply_text") or ""))
        lines.append("")
    return "\n".join(lines)


def is_warnings_command(text: str | None) -> bool:
    return bool(text and _WARNINGS_COMMAND_RE.match(text.strip()))


def handle_warnings_command(bot, chat_id, text, storage) -> bool:
    """Admin ``/warnings``: table content as a .txt document.

    True when consumed. Non-admins get silence (like /logs),
    fail-closed on role-check errors. Always a document, even
    when empty, so the admin sees the mechanism answered.
    """
    if not is_warnings_command(text):
        return False
    try:
        admin = storage.is_admin(chat_id)
    except Exception:
        logger.exception(
            "Admin check failed for chat %s; denying /warnings.",
            chat_id)
        admin = False
    if not admin:
        logger.info("/warnings denied for chat %s.", chat_id)
        return True
    try:
        rows = storage.list_prompt_warnings(limit=MAX_EXPORT_ROWS)
    except Exception:
        logger.exception("Could not read prompt warnings.")
        bot.send_message(
            chat_id,
            "⚠️ Non riesco a leggere i warning. La migrazione "
            "0022 è stata applicata?")
        return True
    buffer = io.BytesIO(format_warnings(rows).encode("utf-8"))
    buffer.name = "deutsch-warnings.txt"
    bot.send_document(
        chat_id, buffer,
        caption=f"⚠️ Prompt warnings ({len(rows)} record, "
                f"max {MAX_EXPORT_ROWS} più recenti)")
    return True
