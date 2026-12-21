"""
"Word of the day" (parola del giorno) and the ``word`` command.

Morning and manual words come from a shared pre-generated
queue (Federico, 2026-12-21): about 100 words sampled evenly
from every available CEFR context level, shuffled, explained
by Gemini in batch calls of 20 (Gemini does not choose the
words), and consumed by all customers through one monotonic
counter that never resets. When 20 or fewer remain, refill
appends the next 100 in the background; consumed rows are
pruned keeping the last 100 as an emergency reservoir. If
generation fails or is slow and the queue runs out, customers
get repeats from that reservoir served instantly from DB --
never a wait and never per-request Gemini. The on-demand
single-word generation below remains only as bootstrap /
deploy-ahead-of-migration fallback, so a word request never
fails silently.

- Morning: every automatic run, right before the daily
  exercise. ``send_word_of_day`` serves the next queue word;
  failure must never block the exercise. Manual "traduzione"
  does not send it.
- Manual: the ``word`` / ``/word`` command calls
  ``send_manual_word``; it can be repeated, each time serving
  the next queue entry. Failure returns False so the handler
  can reply with a retry message (a manual command must
  answer).

Tracking (storage interface ``get/set_last_word_of_day`` +
``set_last_word``): the morning word and its date are stored
per user, so a morning-task retry does not send a second word.
A manual word updates only the stored word value, never the
date, so it cannot mark the morning word as already sent.
"""
import json
import logging
import random
import re
import socket
import threading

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
QUEUE_BATCH_SIZE = 100
REFILL_THRESHOLD = 20
RESERVOIR_SIZE = 100
GENERATION_CHUNK = 20


def select_word_queue_entries(
    level_contexts: dict[str, str] | None,
    rng: random.Random | None = None,
    target: int = QUEUE_BATCH_SIZE,
    exclude_words=None,
) -> list[dict]:
    """Sample ``target`` entries evenly from available levels.

    Levels whose context is missing, empty or still a TBD
    placeholder have no parseable entries and are skipped, so
    today A1/A2/B1/B2 contribute 25 each (100 total); once
    C1/C2 are seeded the 100 is split as evenly as possible
    across six levels. Words already retained in the queue
    (``exclude_words``) are avoided so a refill does not repeat
    the previous batch; if exclusion leaves a level short, the
    shortfall is filled from its remaining words rather than
    shrinking the batch. A German term selected from one level
    is never selected again from another. The combined
    selection is shuffled, so queue order does not group words
    by level.
    """
    rng = rng or random
    contexts = {
        str(level).strip().upper(): text
        for level, text in (level_contexts or {}).items()
    }
    excluded = {str(w).casefold() for w in (exclude_words or [])}
    available = []
    for level in CONTEXT_LEVELS:
        entries = parse_word_list(contexts.get(level))
        if entries:
            available.append((level, entries))
    if not available or target <= 0:
        return []
    base, extra = divmod(target, len(available))
    selected: list[dict] = []
    seen: set[str] = set()
    for index, (level, entries) in enumerate(available):
        quota = base + (1 if index < extra else 0)
        fresh = [e for e in entries
                 if e["back"].casefold() not in seen
                 and e["back"].casefold() not in excluded]
        rng.shuffle(fresh)
        chosen = fresh[:quota]
        if len(chosen) < quota:
            rest = [e for e in entries
                    if e["back"].casefold() not in seen
                    and e not in chosen]
            rng.shuffle(rest)
            chosen += rest[:quota - len(chosen)]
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


def generate_word_explanations(gemini, selected_entries: list[dict]) -> list[dict]:
    """Build explanations for the selected queue entries.

    One batch Gemini call for the whole shuffled selection.
    The returned chunk keeps the system-selected words and
    order even if Gemini reorders, renames or adds entries:
    messages are matched back by German term, extras ignored.
    A missing message is topped up with one individual
    explanation call for that selected word only -- never a
    Gemini-picked replacement.  Raises when Gemini fails
    outright, so callers fall back instead of storing a broken
    chunk.
    """
    if not selected_entries:
        raise ValueError("No context entries selected for word queue")
    parsed = _parse_pool(
        gemini.generate_content(Prompts.word_queue(selected_entries))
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
        entries.append({"level": selected.get("level"),
                        "word": german, "message": message})
    return entries


def ensure_word_queue(
    storage,
    gemini,
    rng: random.Random | None = None,
) -> bool:
    """Refills the queue when 20 or fewer words remain.

    No-op True while the queue is healthy. Otherwise claims
    the refill lease (one instance generates; the other skips)
    and appends the next 100 words, generated in chunks of 20
    so a partial failure still lands the chunks that succeeded.
    Never raises: False means the queue is empty/unavailable
    and the caller falls back; True means words can be served
    (fresh or reservoir) even if this refill attempt failed.
    """
    if getattr(storage, "supports_word_queue", False) is not True:
        return False
    try:
        status = storage.get_word_queue_status()
        if status["remaining"] > REFILL_THRESHOLD:
            return True
        if not storage.claim_word_queue_refill(
                socket.gethostname()):
            logger.info(
                "Word queue refill claimed by another instance; "
                "skipping generation (remaining=%d).",
                status["remaining"],
            )
            return status["total"] > 0
        selected = select_word_queue_entries(
            storage.get_level_contexts(), rng=rng,
            exclude_words=storage.get_word_queue_words(),
        )
        if not selected:
            logger.warning(
                "No parseable level contexts; word queue not "
                "refilled (reservoir/fallback applies).")
            return status["total"] > 0
        appended = 0
        for start in range(0, len(selected), GENERATION_CHUNK):
            chunk = selected[start:start + GENERATION_CHUNK]
            entries = generate_word_explanations(gemini, chunk)
            storage.append_word_queue(entries)
            appended += len(entries)
        try:
            storage.prune_word_queue(keep_behind=RESERVOIR_SIZE)
        except Exception as e:
            logger.warning("Word queue prune failed: %s", e)
        logger.info(
            "Word queue refilled: appended %d words "
            "(remaining was %d).", appended, status["remaining"],
        )
        return True
    except Exception as e:
        logger.warning(
            "Word queue refill failed (reservoir/fallback "
            "applies): %s", e,
        )
        try:
            return storage.get_word_queue_status()["total"] > 0
        except Exception:
            return False


_refill_lock = threading.Lock()
_refill_inflight = False


def trigger_word_queue_refill(storage, gemini) -> None:
    """Starts a background refill; at most one per process.

    The DB lease arbitrates across instances. Serving never
    waits on this thread.
    """
    global _refill_inflight
    with _refill_lock:
        if _refill_inflight:
            return
        _refill_inflight = True

    def run():
        global _refill_inflight
        try:
            ensure_word_queue(storage, gemini)
        finally:
            with _refill_lock:
                _refill_inflight = False

    threading.Thread(
        target=run, daemon=True, name="word-queue-refill",
    ).start()


def take_queue_word(storage, gemini):
    """Next queue entry; (word, message) or None.

    Advances the global counter when a fresh row exists and
    triggers background refill at 20 remaining. When the queue
    is exhausted (generation slow/failed), serves a random
    reservoir repeat without advancing the counter. Only a
    completely empty queue (bootstrap / migration not applied)
    generates synchronously here; None then lets the caller
    use the single-word fallback.
    """
    if getattr(storage, "supports_word_queue", False) is not True:
        return None
    try:
        entry = storage.take_next_queue_word()
        if entry is None:
            status = storage.get_word_queue_status()
            if status["total"] == 0:
                if not ensure_word_queue(storage, gemini):
                    return None
                entry = storage.take_next_queue_word()
            if entry is None:
                entry = storage.take_reservoir_queue_word()
                if entry is not None:
                    logger.warning(
                        "Word queue exhausted; serving reservoir "
                        "repeat %s while refill retries.",
                        entry.get("word"),
                    )
                    trigger_word_queue_refill(storage, gemini)
        elif entry.get("remaining", REFILL_THRESHOLD + 1) \
                <= REFILL_THRESHOLD:
            trigger_word_queue_refill(storage, gemini)
        if entry and str(entry.get("message") or "").strip():
            return entry["word"], entry["message"].strip()
    except Exception as e:
        logger.warning(
            "Word queue take failed (single-word fallback "
            "applies): %s", e,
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

        pooled = take_queue_word(storage, gemini)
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
) -> bool:
    """Sends the next pre-generated queue word for ``word``.

    Repeatable: each call advances the shared queue counter
    and serves that entry, so a manual ask costs no Gemini
    call.  Records the word value only -- never the morning
    date -- so it cannot suppress the morning word.  Never
    raises; False lets the handler reply with a retry message.

    Only an empty queue (bootstrap / migration not applied)
    falls back to single-word generation rather than leaving
    the command silent.
    """
    try:
        pooled = take_queue_word(storage, gemini)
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
