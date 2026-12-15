"""Per-word spoiler post-processing for exercises/flashcards.

Federico's UX choice: each translation is hidden behind its
OWN Telegram spoiler, so tapping reveals only that word --
never one big spoiler block revealing everything at once.

The prompts ask Gemini for exactly that, but model output is
not trusted: this module deterministically

- converts parenthetical vocabulary translations in the daily
  exercise -- ``ieri (gestern)`` -- into individual spoilers
  ``ieri <tg-spoiler>gestern</tg-spoiler>``, while leaving
  grammar notes in parentheses untouched;
- splits a grouped multi-line spoiler (the old flashcards
  failure mode: one tap reveals every card) into one spoiler
  per line/card;
- flattens nested spoiler tags;
- HTML-escapes the surrounding text so the result is safe to
  send with Telegram HTML parse mode (the exercise was
  previously sent as plain text, where spoiler tags would
  have shown literally).
"""

import html
import re

_SPOILER_OPEN = "<tg-spoiler>"
_SPOILER_CLOSE = "</tg-spoiler>"
_SPOILER_RE = re.compile(
    r"<tg-spoiler>(.*?)</tg-spoiler>", re.IGNORECASE | re.DOTALL,
)

# Parenthetical contents that are grammar/explanation notes,
# not vocabulary translations. Italian + German grammar terms
# and explanation markers; matched case-insensitively as whole
# words inside the parentheses.
_GRAMMAR_NOTE_WORDS = {
    "dativo", "accusativo", "nominativo", "genitivo",
    "dativ", "akkusativ", "nominativ", "genitiv",
    "perfekt", "präteritum", "präsens", "futur",
    "konjunktiv", "imperativ", "infinitiv", "infinito",
    "participio", "partizip", "ausiliare", "hilfsverb",
    "letteralmente", "wörtlich", "attenzione", "nota",
    "esempio", "beispiel", "regola", "verbo", "sostantivo",
    "aggettivo", "avverbio", "preposizione", "articolo",
    "plurale", "singolare", "maschile", "femminile",
    "neutro", "caso", "declinazione", "coniugazione",
}

# A parenthetical translation in the daily exercise follows
# the Italian word it translates: ``stazione (der Bahnhof)``.
# Content is short (1-4 words: article + noun, infinitive,
# adjective...), with no sentence punctuation or colon.
_PAREN_RE = re.compile(r"\(([^()\n]{1,60})\)")


def _is_grammar_note(content: str) -> bool:
    words = re.findall(r"[A-Za-zÀ-ÿß]+", content.lower())
    return any(w in _GRAMMAR_NOTE_WORDS for w in words)


def _looks_like_translation(content: str) -> bool:
    text = content.strip()
    if not text or ":" in text or ";" in text:
        return False
    if any(ch in text for ch in ".!?"):
        return False
    words = text.split()
    if not 1 <= len(words) <= 4:
        return False
    if _is_grammar_note(text):
        return False
    # Must contain at least one letter (not a year/number note
    # like "(1914)" from the historical narrative).
    return any(ch.isalpha() for ch in text)


def parenthetical_translations_to_spoilers(text: str) -> str:
    """``ieri (gestern)`` -> ``ieri <tg-spoiler>gestern</tg-spoiler>``.

    Only short parentheticals that look like vocabulary
    translations are converted; grammar notes, years and
    explanations stay in parentheses. Parentheticals already
    inside a spoiler are left alone.
    """
    if not text:
        return text

    # Process only the segments outside existing spoilers.
    parts = _SPOILER_RE.split(text)
    # split with one group: [outside, inside, outside, ...]
    for i in range(0, len(parts), 2):
        def _replace(match: re.Match) -> str:
            content = match.group(1).strip()
            if _looks_like_translation(content):
                return f"{_SPOILER_OPEN}{content}{_SPOILER_CLOSE}"
            return match.group(0)

        parts[i] = _PAREN_RE.sub(_replace, parts[i])

    # Reassemble, restoring the spoiler tags split() removed.
    out = parts[0]
    for i in range(1, len(parts), 2):
        out += f"{_SPOILER_OPEN}{parts[i]}{_SPOILER_CLOSE}"
        if i + 1 < len(parts):
            out += parts[i + 1]
    return out


def split_grouped_spoilers(text: str) -> str:
    """One spoiler per line/card, never one block for all.

    A spoiler spanning several non-empty lines (e.g. all 10
    flashcard answers grouped) is split so each line reveals
    independently. Single-line spoilers are unchanged.
    """
    if not text:
        return text

    def _split(match: re.Match) -> str:
        content = match.group(1)
        lines = content.split("\n")
        non_empty = [ln for ln in lines if ln.strip()]
        if len(non_empty) <= 1:
            return match.group(0)
        return "\n".join(
            f"{_SPOILER_OPEN}{ln.strip()}{_SPOILER_CLOSE}"
            if ln.strip() else ""
            for ln in lines
        )

    return _SPOILER_RE.sub(_split, text)


def flatten_nested_spoilers(text: str) -> str:
    """Remove spoiler tags nested inside another spoiler."""
    if not text:
        return text

    def _flatten(match: re.Match) -> str:
        inner = re.sub(
            r"</?tg-spoiler>", "", match.group(1),
            flags=re.IGNORECASE,
        )
        return f"{_SPOILER_OPEN}{inner}{_SPOILER_CLOSE}"

    # Repeat: flattening one level can expose another pairing.
    previous = None
    while previous != text:
        previous = text
        text = _SPOILER_RE.sub(_flatten, text)
    return text


def escape_preserving_spoilers(text: str) -> str:
    """HTML-escape text, keeping only tg-spoiler tags intact.

    Model output may contain raw <, > or & (comparisons,
    arrows); sent with HTML parse mode those would break
    Telegram parsing. Spoiler tags we generated/kept survive.
    """
    if not text:
        return text
    parts = _SPOILER_RE.split(text)
    for i, part in enumerate(parts):
        parts[i] = html.escape(part, quote=False)
    out = parts[0]
    for i in range(1, len(parts), 2):
        out += f"{_SPOILER_OPEN}{parts[i]}{_SPOILER_CLOSE}"
        if i + 1 < len(parts):
            out += parts[i + 1]
    return out


def apply_daily_exercise_spoilers(text: str) -> str:
    """Full pipeline for the daily/ancora exercise text.

    Idempotent: already-spoilered text passes through
    unchanged (apart from escaping), so it is safe to apply
    both at generation time and again at send time for
    exercises pre-generated before this change.
    """
    if not text:
        return text
    text = parenthetical_translations_to_spoilers(text)
    text = flatten_nested_spoilers(text)
    text = split_grouped_spoilers(text)
    return escape_preserving_spoilers(text)


def apply_flashcard_spoilers(text: str) -> str:
    """Full pipeline for flashcards: one spoiler per card."""
    if not text:
        return text
    text = flatten_nested_spoilers(text)
    text = split_grouped_spoilers(text)
    text = parenthetical_translations_to_spoilers(text)
    return escape_preserving_spoilers(text)
