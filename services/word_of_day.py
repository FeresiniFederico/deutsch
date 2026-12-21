"""
"Word of the day" (parola del giorno) and the ``word`` command.

The morning word comes from a shared daily pool: a midnight
job generates 20 different words once -- level-independent,
same for everyone -- and stores them in ``word_of_day_pool``.
Each user walks the pool with ``users.word_of_day_index``
(1..20, wrapping), so the morning send costs one batch Gemini
call total instead of two calls per user. The on-demand
single-word generation below remains the morning fallback when
the pool is missing/stale or the backend has no pool (deploy
ahead of migration 0011), so a word request never fails
silently just because the midnight job did not run.

The manual ``word`` command is different (Federico,
2026-12-21): the system itself picks one entry at random from
the user's merged common + personal context and asks Gemini
only to build the explanation for that selected word. Gemini
does not choose the word.

- Morning: every automatic run, right before the daily
  exercise. The word is generated with the exercise
  (``generate_word_message``, at 04:00 pre-generation or on
  the fly) and the stored message is sent at 07:00 via
  ``send_word_message``; ``send_word_of_day`` remains the
  generate-and-send-in-one helper. Failure policy: it must
  never block the exercise — any failure is logged and
  skipped. Manual "traduzione" does not send it.
- Manual: the ``word`` / ``/word`` command calls
  ``send_manual_word``; it can be repeated, each time picking
  another random entry from the merged context. Failure
  returns False so the handler can reply with a retry message
  (a manual command must answer).

Tracking (storage interface ``get/set_last_word_of_day`` +
``set_last_word``): the morning word and its date are stored
per user, so a morning-task retry does not send a second word
and the next pick avoids repeating the last one. A manual
word updates only the stored word value, never the date, so
it cannot mark the morning word as already sent.
"""
import json
import logging
import random
import re
import socket

from prompts.templates import Prompts
from services.word_list import parse_word_list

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


def generate_context_word_message(
    storage,
    chat_id,
    gemini,
    level: str | None,
    rng: random.Random | None = None,
) -> tuple[str, str] | None:
    """Explain one system-picked random context entry.

    ``storage.get_context`` is the merged common level list +
    personal list.  The existing word-list parser collapses
    duplicates by German term, with the later personal entry
    winning over the common translation.  One parsed entry is
    chosen uniformly at random here; Gemini receives only that
    German/Italian pair and builds the reply, so it cannot pick
    a different word.

    Returns ``(german, message)``, or None when the context has
    no parseable entries.  Gemini failures and empty replies
    raise, leaving the failure policy to the caller.
    """
    entries = parse_word_list(storage.get_context(chat_id))
    if not entries:
        return None
    entry = (rng or random).choice(entries)
    german = entry["back"]
    italian = entry["front"]
    reply = gemini.generate_content(Prompts.word_of_day(
        german=german,
        italian=italian,
        level=level,
        title="Nuova parola",
    ))
    if not reply or not reply.strip():
        raise ValueError("Gemini returned empty word explanation")
    return german, reply.strip()


POOL_SIZE = 20


def _parse_pool(reply: str) -> list[dict]:
    """Parses Gemini's JSON word-pool array; [] when unusable.

    Keeps entries with a word and a message, de-duplicated by
    German word (case-insensitive), in reply order.
    """
    if not reply:
        return []
    match = re.search(r"\[.*\]", reply, re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    entries, seen = [], set()
    for item in data:
        if not isinstance(item, dict):
            continue
        german = str(item.get("german") or "").strip()
        message = str(item.get("message") or "").strip()
        if not german or not message:
            continue
        key = german.lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append({"word": german, "message": message})
    return entries


def generate_word_pool(gemini, count: int = POOL_SIZE) -> list[dict]:
    """Generates ``count`` pool entries; one batch Gemini call.

    Validates count/uniqueness; a short or duplicated batch is
    topped up with individual generations (level-independent)
    until ``count`` distinct words exist. Raises when Gemini
    fails outright -- callers keep yesterday's behaviour
    (single-word fallback) instead of storing a broken pool.
    """
    entries = _parse_pool(
        gemini.generate_content(Prompts.word_pool(count))
    )[:count]
    seen = {e["word"].lower() for e in entries}
    attempts = 0
    while len(entries) < count and attempts < count:
        attempts += 1
        german, message = generate_word_message(
            gemini, None,
            avoid_word=", ".join(sorted(seen)) or None,
            title="Parola del giorno",
        )
        if german.lower() in seen:
            continue
        seen.add(german.lower())
        entries.append({"word": german, "message": message})
    if len(entries) < count:
        raise ValueError(
            f"Word pool generation produced {len(entries)}/"
            f"{count} distinct words"
        )
    return entries


def ensure_word_pool(storage, gemini, today_str: str) -> bool:
    """Makes sure today's pool exists; True when ready.

    No-op True when a full pool is already stored. Generates
    and stores it otherwise (midnight job, startup catch-up,
    or first ask of the day). Never raises: False lets the
    caller fall back to single-word generation.
    """
    if getattr(storage, "supports_word_pool", False) is not True:
        return False
    try:
        existing = storage.get_word_pool(today_str)
        if len(existing) >= POOL_SIZE:
            return True
        # Multi-instance claim (migration 0016): only the
        # instance that inserts today's claim row generates;
        # the other skips (its callers fall back to the
        # single-word path until the pool lands). An expired
        # claim (>10 min, owner crashed) can be taken over.
        if not storage.claim_word_pool(
                today_str, socket.gethostname()):
            logger.info(
                "Word pool for %s claimed by another instance; "
                "skipping generation.", today_str,
            )
            return False
        entries = generate_word_pool(gemini, POOL_SIZE)
        storage.save_word_pool(today_str, entries)
        logger.info(
            "Word pool for %s generated and stored (%d words).",
            today_str, len(entries),
        )
        return True
    except Exception as e:
        logger.warning(
            "Word pool ensure failed for %s (single-word "
            "fallback applies): %s", today_str, e,
        )
        return False


def take_pool_word(storage, gemini, chat_id, today_str: str):
    """Next pool entry for this user; (word, message) or None.

    Increments the user's index (wrapping 1..20). Ensures the
    pool first when today's is missing/stale. None means the
    caller should use the single-word fallback.
    """
    if getattr(storage, "supports_word_pool", False) is not True:
        return None
    try:
        entry = storage.take_next_pool_word(chat_id, today_str)
        if entry is None:
            if not ensure_word_pool(storage, gemini, today_str):
                return None
            entry = storage.take_next_pool_word(chat_id, today_str)
        if entry and str(entry.get("message") or "").strip():
            return entry["word"], entry["message"].strip()
    except Exception as e:
        logger.warning(
            "Word pool take failed for chat %s (single-word "
            "fallback applies): %s", chat_id, e,
        )
    return None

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

        pooled = take_pool_word(storage, gemini, chat_id, today_str)
        if pooled is not None:
            german, reply = pooled
        else:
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
    level: str | None = None,
    rng: random.Random | None = None,
) -> bool:
    """Sends one random context word for the ``word`` command.

    The system picks uniformly from the merged common +
    personal context; Gemini only writes the explanation for
    the selected entry.  Repeatable, with no exclusion/retry
    logic.  Records the word value only — never the morning
    date — so it cannot suppress the morning word.  Never
    raises; False lets the handler reply with a retry message.

    If the context somehow has no parseable entries, the old
    Gemini-picks-a-word path remains as a visible-availability
    fallback rather than leaving the command silent.
    """
    try:
        selected = generate_context_word_message(
            storage, chat_id, gemini, level, rng=rng,
        )
        if selected is not None:
            german, reply = selected
        else:
            logger.warning(
                "No parseable context entries for chat %s; "
                "falling back to Gemini word pick.",
                chat_id,
            )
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
