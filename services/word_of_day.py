"""
"Word of the day" (parola del giorno) and the ``word`` command.

Both paths teach a completely NEW German word — one that is
NOT in the user's learning context. Gemini picks a word
appropriate for the user's certificate level (from the DB),
given the merged context word lists (common level list +
personal blob) as an exclusion list; the pick is validated
against the context here and retried once on a collision.
Gemini then writes the Italian explanation: translation,
etymology, derivations/word family and examples.

- Morning: every automatic run, right before the daily
  exercise, ``send_word_of_day`` sends it. Failure policy: it
  must never block the exercise — any failure is logged and
  skipped. Manual "ancora" does not send it.
- Manual: the ``word`` / ``/word`` command calls
  ``send_manual_word``; it can be repeated, each time teaching
  another new word. Failure returns False so the handler can
  reply with a retry message (a manual command must answer).

Tracking (storage interface ``get/set_last_word_of_day`` +
``set_last_word``): the morning word and its date are stored
per user, so it does not repeat on consecutive days and a
morning-task retry does not send a second word. A manual word
updates only the stored word value, never the date, so it
cannot mark the morning word as already sent — but the next
pick (manual or morning) excludes it.
"""
import json
import logging
import re

from prompts.templates import Prompts

logger = logging.getLogger(__name__)

# Separators seen in the word lists: the DB lists and Federico's
# personal list use "=", the built-in fallback lists use "—".
_SEPARATORS = ("=", "—", "–")

# Tokens that never identify a word on their own; excluded from
# the collision check so e.g. "sich freuen auf" collides on
# "freuen", not on "sich"/"auf".
_STOP_TOKENS = {
    "der", "die", "das", "den", "dem", "des", "ein", "eine",
    "sich", "auf", "an", "in", "im", "zu", "zur", "zum", "von",
    "mit", "für", "über", "nach", "bei", "aus", "vor", "um",
}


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


def _word_tokens(german: str) -> set[str]:
    """Identifying tokens of a German entry, for collision checks.

    Parenthetical grammar notes are dropped ("hinzufügen (fügt
    hinzu)" -> {"hinzufügen"}); articles/reflexive/prepositions
    are dropped ("sich freuen auf" -> {"freuen"}). A pick
    collides with the context when any of its tokens is a token
    of a context entry.
    """
    without_notes = re.sub(r"\([^)]*\)", " ", german or "")
    tokens = re.findall(r"[A-Za-zÄÖÜäöüß]+", without_notes.lower())
    return {t for t in tokens if t not in _STOP_TOKENS}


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
    if not german or not italian or not _word_tokens(german):
        return None
    return german, italian


def generate_new_word_message(
    gemini,
    context_text: str,
    level: str | None,
    exclude_word: str | None = None,
    title: str = "Parola del giorno",
) -> tuple[str, str]:
    """Picks a new word and generates its explanation message.

    Returns (german, message). Raises on Gemini failure, empty
    replies, or a pick that still collides with the context
    after one retry — callers decide the failure policy
    (morning: skip silently; manual command: error reply).
    """
    entries = parse_word_entries(context_text)
    excluded_tokens: set[str] = set()
    for german, _italian in entries:
        excluded_tokens |= _word_tokens(german)
    if exclude_word:
        excluded_tokens |= _word_tokens(exclude_word)
    excluded_list = [german for german, _ in entries]
    if exclude_word:
        excluded_list.append(exclude_word)

    chosen: tuple[str, str] | None = None
    for attempt in (1, 2):
        prompt = Prompts.new_word_pick(
            level=level, excluded_words=excluded_list,
        )
        pick = _parse_pick(gemini.generate_content(prompt))
        if pick is None:
            raise ValueError("Gemini returned no usable word pick")
        if not (_word_tokens(pick[0]) & excluded_tokens):
            chosen = pick
            break
        logger.warning(
            "Word pick %r already in learning context "
            "(attempt %d); %s.", pick[0], attempt,
            "retrying" if attempt == 1 else "giving up",
        )
        excluded_list.append(pick[0])
        excluded_tokens |= _word_tokens(pick[0])
    if chosen is None:
        raise ValueError(
            "Gemini kept picking words already in the context"
        )
    german, italian = chosen

    prompt = Prompts.word_of_day(
        german=german, italian=italian, level=level, title=title,
    )
    reply = gemini.generate_content(prompt)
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
    context_text: str,
    level: str | None,
    today_str: str,
    rng=None,
) -> bool:
    """Sends the morning word of the day; True when sent.

    ``rng`` is accepted for backward compatibility and ignored:
    the word is now picked by Gemini as a new word outside the
    context, not sampled from it. Never raises: every failure
    logs and returns False so the exercise still goes out.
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

        german, reply = generate_new_word_message(
            gemini, context_text, level,
            exclude_word=last[0] if last else None,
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
    context_text: str,
    level: str | None,
) -> bool:
    """Sends one new word for the ``word`` command; True when sent.

    Repeatable: each call teaches another new word, excluding
    the context and the last word sent (morning or manual).
    Records the word value only — never the morning date — so
    it cannot suppress tomorrow's/today's morning word. Never
    raises; False lets the handler reply with a retry message.
    """
    try:
        last = _last_word(storage, chat_id)
        german, reply = generate_new_word_message(
            gemini, context_text, level,
            exclude_word=last[0] if last else None,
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
            "Manual new word sent for chat %s: %s", chat_id, german,
        )
        return True
    except Exception as e:
        logger.warning(
            "Manual word failed for chat %s: %s", chat_id, e,
        )
        return False
