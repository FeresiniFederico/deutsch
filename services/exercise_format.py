"""Structured traduzione exercise payload and rendering.

Gemini writes a clean Italian text first and a separate
glossary afterwards.  It no longer has to interrupt every
sentence with parenthetical German equivalents while it is
trying to keep the story coherent.  The bot owns presentation:

- rich message: clean text, then an expandable vocabulary
  table (Italiano | Tedesco);
- plain fallback: the same clean text and vocabulary list;
- storage: one JSON string in the existing exercise_text
  CLOB columns, so next_exercise/current-exercise need no
  schema migration.

Legacy stored exercises (Italian with inline ``word (gloss)``)
are converted deterministically on read: parentheses are
removed from the displayed text and become glossary entries.
"""
import html
import json
import logging
import re

try:
    from telebot.types import InputRichMessage
except ImportError:  # Older pyTelegramBotAPI: text fallback only.
    InputRichMessage = None

from services.exercise_text import clean_exercise_text, is_probably_german

logger = logging.getLogger(__name__)

FORMAT_MARKER = "deutsch_exercise_v2"
MAX_RICH_HTML_CHARS = 32_000
MAX_GLOSSARY_ENTRIES = 80
# Distinct glossary entries / Italian words.  Content words are
# roughly a third of a natural paragraph; repeats need only one
# entry, so the unique-entry ratio is lower than the old
# inline-occurrence ratio.  0.22 accepts a complete glossary
# with margin and rejects the handful-of-glosses regression.
MIN_GLOSSARY_RATIO = 0.22
MIN_GLOSSARY_ENTRIES = 4

_WORD_RE = re.compile(r"[a-zàèéìòùäöüß']+", re.IGNORECASE)
_INLINE_GLOSS_RE = re.compile(
    r"([A-Za-zÀÈÉÌÒÙàèéìòù']+)\s*\(([^()]+)\)")
_PAREN_RE = re.compile(r"\([^)]*\)")


def _normalise_words(value: str) -> list[str]:
    return _WORD_RE.findall((value or "").casefold())


def _clean_field(value, *, max_chars: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.strip().split())
    if not text or len(text) > max_chars:
        return ""
    if "<" in text or ">" in text or "(" in text or ")" in text:
        return ""
    return text


def _normalise_glossary(raw_entries, italian_text: str) -> list[dict]:
    """Valid, de-duplicated entries whose Italian form occurs."""
    if not isinstance(raw_entries, list):
        return []
    text_words = _normalise_words(italian_text)
    text_word_set = set(text_words)
    entries = []
    seen = set()
    for raw in raw_entries[:MAX_GLOSSARY_ENTRIES]:
        if not isinstance(raw, dict):
            continue
        italian = _clean_field(raw.get("italian"), max_chars=80)
        german = _clean_field(raw.get("german"), max_chars=80)
        kind = _clean_field(raw.get("kind"), max_chars=20).lower()
        if not italian or not german:
            continue
        italian_words = _normalise_words(italian)
        if not italian_words:
            continue
        # The prompt asks for the exact form in the text.  A
        # one-word entry must occur as a token; a phrase must
        # occur as a consecutive token sequence.
        if len(italian_words) == 1:
            occurs = italian_words[0] in text_word_set
        else:
            occurs = any(
                text_words[i:i + len(italian_words)] == italian_words
                for i in range(
                    len(text_words) - len(italian_words) + 1)
            )
        if not occurs:
            continue
        key = (italian.casefold(), german.casefold())
        if key in seen:
            continue
        seen.add(key)
        entry = {"italian": italian, "german": german}
        if kind in {"noun", "verb", "adjective",
                    "sostantivo", "verbo", "aggettivo"}:
            entry["kind"] = kind
        entries.append(entry)
    return entries


def _payload_from_legacy_text(text: str) -> dict | None:
    """Convert inline ``word (gloss)`` text to clean+glossary."""
    raw = clean_exercise_text(text or "")
    if not raw:
        return None
    glossary = []
    seen = set()
    for italian, german in _INLINE_GLOSS_RE.findall(raw):
        italian = italian.strip()
        german = " ".join(german.strip().split())
        key = (italian.casefold(), german.casefold())
        if italian and german and key not in seen:
            seen.add(key)
            glossary.append(
                {"italian": italian, "german": german})
    clean = _PAREN_RE.sub("", raw)
    clean = re.sub(r"\s+([,.;:!?])", r"\1", clean)
    clean = re.sub(r"[ \t]{2,}", " ", clean).strip()
    if not clean:
        return None
    return {"italian_text": clean, "glossary": glossary}


def parse_exercise_payload(reply: str) -> dict | None:
    """Payload from Gemini JSON, legacy JSON, or plain text.

    New shape::

        {"scenario": "...", "italian_text": "clean Italian",
         "glossary": [{"italian": "mercato",
                       "german": "der Markt",
                       "kind": "noun"}, ...]}

    A legacy reply whose italian_text still contains inline
    parentheses is salvaged deterministically instead of
    spending another Gemini call.
    """
    text = (reply or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            data = None
        if isinstance(data, dict):
            italian = data.get("italian_text")
            if not isinstance(italian, str) or not italian.strip():
                return None
            italian = clean_exercise_text(italian)
            if _PAREN_RE.search(italian):
                return _payload_from_legacy_text(italian)
            glossary = _normalise_glossary(
                data.get("glossary"), italian)
            return {"italian_text": italian, "glossary": glossary}
    return _payload_from_legacy_text(text)


def has_enough_glossary(payload: dict | None) -> bool:
    """Coverage gate for the separate glossary.

    This is a density/presence check, not proof every content
    word is present: entries must occur in the clean text and
    distinct entries must cover at least MIN_GLOSSARY_RATIO of
    its words (with an absolute floor for short texts).
    """
    if not payload:
        return False
    words = _normalise_words(payload.get("italian_text") or "")
    glossary = payload.get("glossary") or []
    if len(words) < 8 or len(glossary) < MIN_GLOSSARY_ENTRIES:
        return False
    return len(glossary) / len(words) >= MIN_GLOSSARY_RATIO


def is_valid_exercise_payload(payload: dict | None) -> bool:
    return bool(
        payload
        and payload.get("italian_text")
        and not is_probably_german(payload["italian_text"])
        and has_enough_glossary(payload)
    )


def serialize_exercise_payload(payload: dict) -> str:
    """Canonical JSON for existing exercise_text CLOB columns."""
    return json.dumps(
        {
            "format": FORMAT_MARKER,
            "italian_text": payload["italian_text"],
            "glossary": payload.get("glossary") or [],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def parse_stored_exercise(value) -> dict | None:
    """Stored v2 JSON or legacy inline-gloss text -> payload."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict) and \
                data.get("format") == FORMAT_MARKER:
            italian = data.get("italian_text")
            if isinstance(italian, str) and italian.strip():
                italian = italian.strip()
                return {
                    "italian_text": italian,
                    "glossary": _normalise_glossary(
                        data.get("glossary"), italian),
                }
            return None
    return _payload_from_legacy_text(text)


def exercise_context_text(payload: dict) -> str:
    """Clean text + glossary for the correction prompt."""
    lines = [payload["italian_text"]]
    glossary = payload.get("glossary") or []
    if glossary:
        lines.append("")
        lines.append("Aiuto parole (italiano = tedesco):")
        lines.extend(
            f"- {entry['italian']} = {entry['german']}"
            for entry in glossary
        )
    return "\n".join(lines)


def render_exercise_plain(
    payload: dict,
    *,
    intro: str = "🌅",
    footer: str = "✍️ Gute Übersetzung!",
) -> str:
    """Plain fallback: clean text, then vocabulary list."""
    parts = [f"{intro} {payload['italian_text']}".strip()]
    glossary = payload.get("glossary") or []
    if glossary:
        parts.append(
            "📚 Aiuto parole:\n" + "\n".join(
                f"• {entry['italian']} — {entry['german']}"
                for entry in glossary
            )
        )
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def _esc(value: str) -> str:
    return html.escape(str(value or ""), quote=False)


def render_exercise_rich_html(
    payload: dict,
    *,
    intro: str = "🌅",
    footer: str = "✍️ Gute Übersetzung!",
) -> str:
    """Clean text + expandable native vocabulary table."""
    paragraphs = [
        p.strip() for p in payload["italian_text"].split("\n")
        if p.strip()
    ]
    blocks = []
    for index, paragraph in enumerate(paragraphs):
        prefix = f"{intro} " if index == 0 and intro else ""
        blocks.append(f"<p>{_esc(prefix + paragraph)}</p>")
    glossary = payload.get("glossary") or []
    if glossary:
        rows = "".join(
            "<tr>"
            f"<td>{_esc(entry['italian'])}</td>"
            f"<td><b>{_esc(entry['german'])}</b></td>"
            "</tr>"
            for entry in glossary
        )
        blocks.append(
            "<details>"
            f"<summary>📚 Aiuto parole ({len(glossary)})</summary>"
            "<table bordered striped>"
            "<tr><th>Italiano</th><th>Tedesco</th></tr>"
            f"{rows}</table></details>"
        )
    if footer:
        blocks.append(f"<p>{_esc(footer)}</p>")
    return "".join(blocks)


def _rich_rejected(error: Exception) -> bool:
    if isinstance(error, (AttributeError, TypeError, ValueError)):
        return True
    error_code = getattr(error, "error_code", None)
    return isinstance(error_code, int) and 400 <= error_code < 500


def send_exercise(
    bot,
    chat_id,
    payload: dict,
    *,
    reply_markup=None,
    intro: str = "🌅",
    footer: str = "✍️ Gute Übersetzung!",
) -> None:
    """Send one exercise message, rich first, plain fallback.

    The reply keyboard rides on whichever rendering is sent,
    so it remains the last markup.  Unknown rich failures
    propagate: Telegram may have accepted the message, and a
    plain retry could duplicate the exercise.
    """
    rich_html = render_exercise_rich_html(
        payload, intro=intro, footer=footer)
    if InputRichMessage is not None and \
            len(rich_html) <= MAX_RICH_HTML_CHARS:
        try:
            bot.send_rich_message(
                chat_id,
                InputRichMessage(html=rich_html),
                reply_markup=reply_markup,
            )
            return
        except Exception as e:
            if not _rich_rejected(e):
                raise
            logger.info(
                "Rich exercise rejected for chat %s (%s); "
                "falling back to plain vocabulary list.",
                chat_id, e,
            )
    bot.send_message(
        chat_id,
        render_exercise_plain(
            payload, intro=intro, footer=footer),
        reply_markup=reply_markup,
    )
