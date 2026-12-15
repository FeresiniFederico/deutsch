"""
"Word of the day" (parola del giorno) and the ``word`` command.

Both paths teach one random German word appropriate for the
user's certificate level (from the DB). It does not matter
whether the word is already in the learning context or not —
any random word is fine, so there is no exclusion list, no
collision check and no retry. Gemini picks the word (asked
only not to repeat the last word sent), then writes the
Italian explanation: translation, etymology, derivations/
word family and examples.

- Morning: every automatic run, right before the daily
  exercise. The word is generated with the exercise
  (``generate_word_message``, at 04:00 pre-generation or on
  the fly) and the stored message is sent at 07:00 via
  ``send_word_message``; ``send_word_of_day`` remains the
  generate-and-send-in-one helper. Failure policy: it must
  never block the exercise — any failure is logged and
  skipped. Manual "ancora" does not send it.
- Manual: the ``word`` / ``/word`` command calls
  ``send_manual_word``; it can be repeated, each time teaching
  another word. Failure returns False so the handler can reply
  with a retry message (a manual command must answer).

Tracking (storage interface ``get/set_last_word_of_day`` +
``set_last_word``): the morning word and its date are stored
per user, so a morning-task retry does not send a second word
and the next pick avoids repeating the last one. A manual
word updates only the stored word value, never the date, so
it cannot mark the morning word as already sent.
"""
import json
import logging
import re

from prompts.templates import Prompts

logger = logging.getLogger(__name__)


def _parse_pick(reply: str) -> tuple[str, str] | None:
    """Parses Gemini's JSON word pick; None when unusable."""
    if not reply:
        return None
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return None
    german = str(data.get("german") or "").strip()
    italian = str(data.get("italian") or "").strip()
    if not german or not italian:
        return None
    return german, italian


def generate_word_message(
    gemini,
    level: str | None,
    avoid_word: str | None = None,
    title: str = "Parola del giorno",
) -> tuple[str, str]:
    """Picks a random word and generates its explanation.

    Returns (german, message). Raises on Gemini failure or
    empty/unusable replies — callers decide the failure policy
    (morning: skip silently; manual command: error reply).
    """
    pick = _parse_pick(gemini.generate_content(
        Prompts.new_word_pick(level=level, avoid_word=avoid_word)
    ))
    if pick is None:
        raise ValueError("Gemini returned no usable word pick")
    german, italian = pick

    reply = gemini.generate_content(Prompts.word_of_day(
        german=german, italian=italian, level=level, title=title,
    ))
    if not reply or not reply.strip():
        raise ValueError("Gemini returned empty word explanation")
    return german, reply.strip()


def _send_reply(bot, chat_id, reply: str) -> None:
    """Sends the explanation; plain-text fallback on bad HTML."""
    try:
        bot.send_message(chat_id, reply, parse_mode="HTML")
    except Exception as e:
        logger.warning(
            "Word message HTML send failed for chat %s (%s); "
            "plain-text fallback.", chat_id, e,
        )
        plain = re.sub(r"</?[a-zA-Z][^>]*>", "", reply)
        bot.send_message(chat_id, plain)


def send_word_message(bot, chat_id, reply: str) -> None:
    """Sends a previously generated word message.

    Used by the morning send for pre-generated content
    (services/daily_pregen.py): the message was generated at
    04:00 and stored, so sending is all that is left. Raises
    on Telegram failure; the caller decides whether that
    blocks the exercise (it must not).
    """
    _send_reply(bot, chat_id, reply)


def _last_word(storage, chat_id) -> tuple[str, str] | None:
    try:
        return storage.get_last_word_of_day(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read last word for chat %s: %s", chat_id, e,
        )
        return None


def send_word_of_day(
    bot,
    chat_id,
    storage,
    gemini,
    level: str | None,
    today_str: str,
) -> bool:
    """Sends the morning word of the day; True when sent.

    Never raises: every failure logs and returns False so the
    exercise still goes out.
    """
    try:
        last = _last_word(storage, chat_id)
        # Already sent today (e.g. morning-task retry after the
        # exercise failed): do not send a second word. A manual
        # "word" never sets the date, so it cannot trigger this.
        if last and last[1] == today_str:
            logger.info(
                "Word of the day already sent today for chat %s; "
                "skipping.", chat_id,
            )
            return False

        german, reply = generate_word_message(
            gemini, level,
            avoid_word=last[0] if last else None,
            title="Parola del giorno",
        )
        _send_reply(bot, chat_id, reply)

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


def send_manual_word(
    bot,
    chat_id,
    storage,
    gemini,
    level: str | None,
) -> bool:
    """Sends one random word for the ``word`` command.

    Repeatable: each call teaches another word, avoiding only
    the last word sent (morning or manual). Records the word
    value only — never the morning date — so it cannot
    suppress the morning word. Never raises; False lets the
    handler reply with a retry message.
    """
    try:
        last = _last_word(storage, chat_id)
        german, reply = generate_word_message(
            gemini, level,
            avoid_word=last[0] if last else None,
            title="Nuova parola",
        )
        _send_reply(bot, chat_id, reply)
        try:
            storage.set_last_word(german, chat_id)
        except Exception as e:
            logger.warning(
                "Could not record manual word for chat %s: %s",
                chat_id, e,
            )
        logger.info(
            "Manual word sent for chat %s: %s", chat_id, german,
        )
        return True
    except Exception as e:
        logger.warning(
            "Manual word failed for chat %s: %s", chat_id, e,
        )
        return False
