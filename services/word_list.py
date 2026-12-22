"""Parsing/sampling of the word-list learning context.

The context is a plain word list (``German = Italian`` or
``- German — Italian`` lines, common level list plus the
personal list). Flashcards parse it deterministically, and the
traduzione exercise samples 10 entries from it instead of
sending the whole (large, mostly German) context to the LLM:
a huge German word list in the prompt is what made Gemini
answer with a German exercise text instead of an Italian one
(Federico, 2026-12-20).
"""
import random
import re

_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BULLET_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+\s*[.)])\s*")
# Separator preference: "=" first (personal list, verb principal
# parts keep their hyphens), then em/en dash (common lists),
# then a spaced hyphen. Unspaced hyphens inside words never split.
_SEPARATORS = ("=", "\u2014", "\u2013", " - ")
_MAX_ENTRY_CHARS = 120

EXERCISE_WORD_COUNT = 10


def _clean(text) -> str:
    if not isinstance(text, str):
        return ""
    text = _TAG_RE.sub("", text)
    return text.strip().strip("*_`").strip()


def _split_entry(line: str) -> tuple[str, str] | None:
    for sep in _SEPARATORS:
        if sep in line:
            german, italian = line.split(sep, 1)
            german, italian = _clean(german), _clean(italian)
            if german and italian:
                return german, italian
            return None
    return None


def parse_word_list(context: str | None) -> list[dict]:
    """Entries from a word-list context, front=Italian, back=German.

    Malformed lines (headers, prose, missing side, overlong
    entries) are ignored. Duplicates collapse by German term,
    later entries winning, so a personal entry overrides the
    common list's translation of the same word. Grammar notes
    in parentheses are kept as part of the German side.
    """
    entries: dict[str, dict] = {}
    for raw in (context or "").splitlines():
        line = _BULLET_RE.sub("", raw).strip()
        if not line or line.endswith(":"):
            continue
        pair = _split_entry(line)
        if pair is None:
            continue
        german, italian = pair
        if len(german) > _MAX_ENTRY_CHARS or len(italian) > _MAX_ENTRY_CHARS:
            continue
        entries[german.casefold()] = {
            "front": italian, "back": german, "example": "",
        }
    return list(entries.values())


def sample_context_words(context: str | None,
                         count: int = EXERCISE_WORD_COUNT,
                         rng: random.Random | None = None) -> list[dict]:
    """``count`` random entries from the context, no replacement.

    Fewer when the context holds fewer parseable entries.
    """
    entries = parse_word_list(context)
    rng = rng or random
    return rng.sample(entries, min(count, len(entries)))


def format_word_entries(entries: list[dict]) -> str:
    """Sampled entries as ``German = Italian`` lines for a prompt."""
    return "\n".join(
        f"{entry['back']} = {entry['front']}" for entry in entries
    )
