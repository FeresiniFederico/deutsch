"""
"Word of the day" (parola del giorno) and the ``word`` command.

Morning and manual words come from a shared daily pool: a
midnight job samples five words from every available CEFR
context level, shuffles them, asks Gemini in one batch call to
build the explanations, and stores the result in
``word_of_day_pool`` (Federico, 2026-12-21). Gemini does not
choose the words. Each user walks the pool with
``users.word_of_day_index`` (wrapping over the pool size), so
serving a word costs no Gemini call. The on-demand single-word
generation below remains the fallback when the pool is
missing/stale or the backend has no pool (deploy ahead of
migration 0011), so a word request never fails silently just
because the midnight job did not run.

- Morning: every automatic run, right before the daily
  exercise. The word is generated with the exercise
  (``generate_word_message``, at 04:00 pre-generation or on
  the fly) and the stored message is sent at 07:00 via
  ``send_word_message``; ``send_word_of_day`` remains the
  generate-and-send-in-one helper. Failure policy: it must
  never block the exercise — any failure is logged and
  skipped. Manual "traduzione" does not send it.
- Manual: the ``word`` / ``/word`` command calls
  ``send_manual_word``; it can be repeated, each time serving
  the next pre-generated pool entry. Failure returns False so
  the handler can reply with a retry message (a manual
  command must answer).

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
from datetime import date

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


CONTEXT_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
WORDS_PER_LEVEL = 5
# Five per available level: 20 while A1-B2 are seeded, 30 once
# C1/C2 word lists exist too (migration 0024 widens the pool
# index check accordingly).
MAX_POOL_SIZE = WORDS_PER_LEVEL * len(CONTEXT_LEVELS)


def select_word_pool_entries(
    level_contexts: dict[str, str] | None,
    rng: random.Random | None = None,
    words_per_level: int = WORDS_PER_LEVEL,
) -> list[dict]:
    """Sample ``words_per_level`` entries from every level.

    Levels whose context is missing, empty or still a TBD
    placeholder have no parseable entries and are skipped, so
    today A1/A2/B1/B2 contribute five each (20 total) and
    C1/C2 join automatically once seeded.  A German term
    already selected from an earlier level is not selected
    again from a later one.  The combined selection is
    shuffled, so pool order does not group words by level.
    """
    rng = rng or random
    contexts = {
        str(level).strip().upper(): text
        for level, text in (level_contexts or {}).items()
    }
    selected: list[dict] = []
    seen: set[str] = set()
    for level in CONTEXT_LEVELS:
        entries = [
            entry for entry in parse_word_list(contexts.get(level))
            if entry["back"].casefold() not in seen
        ]
        chosen = rng.sample(
            entries, min(words_per_level, len(entries)))
        for entry in chosen:
            seen.add(entry["back"].casefold())
            selected.append({
                "level": level,
                "german": entry["back"],
                "italian": entry["front"],
            })
    rng.shuffle(selected)
    return selected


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


def generate_word_pool(gemini, selected_entries: list[dict]) -> list[dict]:
    """Build explanations for the selected pool entries.

    One batch Gemini call for the whole shuffled selection.
    The returned pool keeps the system-selected words and
    order even if Gemini reorders, renames or adds entries:
    messages are matched back by German term, extras ignored.
    A missing message is topped up with one individual
    explanation call for that selected word only -- never a
    Gemini-picked replacement.  Raises when Gemini fails
    outright, so callers fall back instead of storing a broken
    pool.
    """
    if not selected_entries:
        raise ValueError("No context entries selected for word pool")
    parsed = _parse_pool(
        gemini.generate_content(Prompts.word_pool(selected_entries))
    )
    messages = {
        entry["word"].casefold(): entry["message"]
        for entry in parsed
    }
    entries = []
    for selected in selected_entries:
        german = selected["german"]
        message = messages.get(german.casefold())
        if not message:
            reply = gemini.generate_content(Prompts.word_of_day(
                german=german,
                italian=selected["italian"],
                level=selected.get("level"),
                title="Parola del giorno",
            ))
            if not reply or not reply.strip():
                raise ValueError(
                    "Gemini returned empty word explanation")
            message = reply.strip()
        entries.append({"word": german, "message": message})
    return entries


def ensure_word_pool(
    storage,
    gemini,
    today_str: str,
    rng: random.Random | None = None,
) -> bool:
    """Makes sure today's pool exists; True when ready.

    The expected pool is five sampled words from every
    available context level, shuffled.  No-op True when a pool
    of that size is already stored.  Generates and stores it
    otherwise (midnight job, startup catch-up, or first ask of
    the day).  Never raises: False lets the caller fall back
    to single-word generation.
    """
    if getattr(storage, "supports_word_pool", False) is not True:
        return False
    try:
        selected = select_word_pool_entries(
            storage.get_level_contexts(), rng=rng)
        if not selected:
            logger.warning(
                "No parseable level contexts; word pool for %s "
                "not generated (single-word fallback applies).",
                today_str,
            )
            return False
        existing = storage.get_word_pool(today_str)
        if len(existing) >= len(selected):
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
        entries = generate_word_pool(gemini, selected)
        storage.save_word_pool(today_str, entries)
        logger.info(
            "Word pool for %s generated and stored (%d words, "
            "five per available context level, shuffled).",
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

    Increments the user's index (wrapping over today's pool
    size). Ensures the pool first when today's is
    missing/stale. None means the caller should use the
    single-word fallback.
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
    today_str: str | None = None,
) -> bool:
    """Sends the next pre-generated pool word for ``word``.

    Repeatable: each call serves the next entry from today's
    shared pool (five sampled words per available context
    level, shuffled, explanations pre-generated in one batch
    call), so a manual ask costs no Gemini call.  Records the
    word value only -- never the morning date -- so it cannot
    suppress the morning word.  Never raises; False lets the
    handler reply with a retry message.

    If today's pool cannot be ensured, the old single-word
    generation remains as a visible-availability fallback
    rather than leaving the command silent.
    """
    try:
        pooled = take_pool_word(
            storage, gemini, chat_id,
            today_str or date.today().isoformat(),
        )
        if pooled is not None:
            german, reply = pooled
        else:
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
