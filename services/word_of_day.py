"""
Morning "word of the day" (parola del giorno).

Every automatic morning run, right before the daily exercise is
sent, the bot picks a random word from the user's merged learning
context (common level word list + personal word-list blob, both
single strings of ``German = Italian`` lines), asks Gemini for
the Italian translation, etymology, derivations/word family and
examples, and sends it as its own message.

Failure policy: the word of the day must never block the morning
exercise. Any failure (no parseable words, Gemini error/empty,
Telegram send error) is logged and skipped; the exercise still
goes out. Manual "ancora" runs do not send it — automatic
morning run only (enforced by the caller in bot.py).

Yesterday's word is remembered per user through the storage
interface (``get/set_last_word_of_day``) so the same word does
not repeat on consecutive days when the list has alternatives.
"""
import logging
import random
import re

from prompts.templates import Prompts

logger = logging.getLogger(__name__)

# Separators seen in the word lists: the DB lists and Federico's
# personal list use "=", the built-in fallback lists use "—".
_SEPARATORS = ("=", "—", "–")


def parse_word_entries(context: str) -> list[tuple[str, str]]:
    """Parses ``German = Italian`` lines from a word-list string.

    Returns de-duplicated (german, italian) pairs in list order.
    Headers ("Parole A1:", "Parole personali:"), blank lines and
    lines without a separator are skipped. A leading "- "/"• "
    bullet is stripped. Grammar notes in parentheses stay part
    of the entry text, exactly as written in the list.
    """
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_line in (context or "").splitlines():
        line = raw_line.strip().lstrip("-•* ").strip()
        if not line:
            continue
        german = italian = ""
        for sep in _SEPARATORS:
            if sep in line:
                german, _, italian = line.partition(sep)
                break
        german, italian = german.strip(), italian.strip()
        if not german or not italian:
            continue
        # Section headers have no translation; a trailing colon
        # on the German side means this was a heading, not a word.
        if german.endswith(":"):
            continue
        key = german.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append((german, italian))
    return entries


def choose_word(
    entries: list[tuple[str, str]],
    exclude: str | None = None,
    rng: random.Random | None = None,
) -> tuple[str, str] | None:
    """Random entry, avoiding ``exclude`` when alternatives exist."""
    if not entries:
        return None
    pool = entries
    if exclude and len(entries) > 1:
        filtered = [
            e for e in entries if e[0].lower() != exclude.strip().lower()
        ]
        if filtered:
            pool = filtered
    return (rng or random).choice(pool)


def send_word_of_day(
    bot,
    chat_id,
    storage,
    gemini,
    context_text: str,
    level: str | None,
    today_str: str,
    rng: random.Random | None = None,
) -> bool:
    """Sends today's word of the day; True when a message went out.

    Never raises: every failure path logs and returns False so
    the caller proceeds to the morning exercise regardless.
    """
    try:
        entries = parse_word_entries(context_text)
        if not entries:
            logger.warning(
                "Word of the day skipped for chat %s: no parseable "
                "words in learning context.", chat_id,
            )
            return False

        last = None
        try:
            last = storage.get_last_word_of_day(chat_id)
        except Exception as e:
            logger.warning(
                "Could not read last word of the day for chat %s: %s",
                chat_id, e,
            )
        # Already sent today (e.g. morning-task retry after the
        # exercise failed): do not send a second word.
        if last and last[1] == today_str:
            logger.info(
                "Word of the day already sent today for chat %s; "
                "skipping.", chat_id,
            )
            return False

        chosen = choose_word(
            entries, exclude=last[0] if last else None, rng=rng,
        )
        if chosen is None:
            return False
        german, italian = chosen

        prompt = Prompts.word_of_day(
            german=german, italian=italian, level=level,
        )
        reply = gemini.generate_content(prompt)
        if not reply or not reply.strip():
            logger.warning(
                "Word of the day skipped for chat %s: Gemini "
                "returned empty reply for %r.", chat_id, german,
            )
            return False

        try:
            bot.send_message(chat_id, reply.strip(), parse_mode="HTML")
        except Exception as e:
            # HTML from the model can be malformed; plain text
            # still delivers the content.
            logger.warning(
                "Word-of-day HTML send failed for chat %s (%s); "
                "plain-text fallback.", chat_id, e,
            )
            plain = re.sub(r"</?[a-zA-Z][^>]*>", "", reply.strip())
            bot.send_message(chat_id, plain)

        try:
            storage.set_last_word_of_day(german, today_str, chat_id)
        except Exception as e:
            logger.warning(
                "Could not record word of the day for chat %s: %s",
                chat_id, e,
            )
        logger.info(
            "Word of the day sent for chat %s: %s", chat_id, german,
        )
        return True
    except Exception as e:
        logger.warning(
            "Word of the day failed for chat %s (exercise still "
            "sent): %s", chat_id, e,
        )
        return False
