"""Deterministic rendering for traduzione corrections.

Gemini returns the correction as structured items rather than a
complete Telegram message.  This module owns the presentation:

- the Italian sentence stays in a quote;
- the student's answer and the corrected sentence sit side by
  side in a native rich-message table, so they are easy to
  compare;
- the explanation follows below the table, as before.

If rich messages are unavailable or Telegram definitely rejects
one, the same items render in the previous stacked text layout.
An unknown delivery failure is not retried as plain text, because
that could duplicate a correction Telegram actually accepted.
"""
import html
import logging
from html.parser import HTMLParser

try:
    from telebot.types import InputRichMessage
except ImportError:  # Older pyTelegramBotAPI: text fallback only.
    InputRichMessage = None

logger = logging.getLogger(__name__)

# Telegram rich messages accept at most 32,768 characters.  Keep a
# small margin for the wrapper markup added around model fields.
MAX_RICH_HTML_CHARS = 32_000

_ALLOWED_INLINE_TAGS = {
    "b", "strong", "i", "em", "u", "s", "strike", "del", "code",
}
_TAG_ALIASES = {
    "strong": "b",
    "em": "i",
    "strike": "s",
    "del": "s",
}


class _InlineHtmlSanitizer(HTMLParser):
    """Keep only Telegram inline tags, without attributes.

    Model fields may contain a little emphasis markup.  Anything
    else (including a table or blockquote invented by the model)
    is removed while its text is retained and escaped.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.open_tags = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            self.parts.append("\n")
            return
        if tag not in _ALLOWED_INLINE_TAGS:
            return
        rendered = _TAG_ALIASES.get(tag, tag)
        self.parts.append(f"<{rendered}>")
        self.open_tags.append(rendered)

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == "br":
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in _ALLOWED_INLINE_TAGS:
            return
        rendered = _TAG_ALIASES.get(tag, tag)
        if rendered not in self.open_tags:
            return
        # Close any still-open inner tags first so the result is
        # always well nested, even if Gemini's markup was not.
        while self.open_tags:
            open_tag = self.open_tags.pop()
            self.parts.append(f"</{open_tag}>")
            if open_tag == rendered:
                break

    def handle_data(self, data):
        self.parts.append(html.escape(data, quote=False))

    def result(self) -> str:
        while self.open_tags:
            self.parts.append(f"</{self.open_tags.pop()}>")
        return "".join(self.parts).strip()


def _inline_html(value) -> str:
    parser = _InlineHtmlSanitizer()
    parser.feed(str(value or ""))
    parser.close()
    return parser.result()


def parse_correction_payload(data) -> dict | None:
    """Normalise Gemini's structured correction, or return None.

    Expected shape::

        {
          "items": [
            {
              "italian": "...",
              "student_answer": "...",
              "correction": "...",
              "explanation": "..."
            }
          ],
          "summary": "...",
          "warning": 1
        }

    ``items`` may be empty when every sentence was correct, but
    then a non-empty summary is required.  Every item must carry
    all four fields; a partial item is rejected as a whole so the
    handler can use its legacy/plain-text fallback instead of
    showing a broken comparison table.
    """
    if not isinstance(data, dict):
        return None
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return None

    items = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            return None
        item = {}
        for field in (
                "italian", "student_answer", "correction",
                "explanation"):
            value = raw_item.get(field)
            if not isinstance(value, str) or not value.strip():
                return None
            item[field] = _inline_html(value)
            if not item[field]:
                return None
        items.append(item)

    summary_value = data.get("summary") or ""
    if not isinstance(summary_value, str):
        return None
    summary = _inline_html(summary_value)
    if not items and not summary:
        return None
    return {"items": items, "summary": summary}


def render_correction_text(payload: dict) -> str:
    """Previous stacked layout, used when rich delivery fails."""
    blocks = []
    for item in payload["items"]:
        blocks.append("\n".join([
            "<blockquote>",
            f"<b>Italiano:</b> {item['italian']}",
            "</blockquote>",
            f"<b><u>Tua risposta:</u></b> {item['student_answer']}",
            f"<b><u>Correzione:</u></b> {item['correction']}",
            f"<b><u>Spiegazione:</u></b> {item['explanation']}",
        ]))
    if payload["summary"]:
        blocks.append(payload["summary"])
    return "\n\n".join(blocks)


def _rich_inline(value: str) -> str:
    """Inline HTML for a rich block/table cell."""
    return value.replace("\n", "<br>")


def render_correction_rich_html(payload: dict) -> str:
    """Quote, comparison table and explanation for each item."""
    blocks = []
    for item in payload["items"]:
        blocks.append(
            "<blockquote>"
            f"<b>Italiano:</b> {_rich_inline(item['italian'])}"
            "</blockquote>"
        )
        blocks.append(
            "<table bordered striped>"
            "<tr><th>Tua risposta</th><th>Correzione</th></tr>"
            "<tr>"
            f"<td>{_rich_inline(item['student_answer'])}</td>"
            f"<td>{_rich_inline(item['correction'])}</td>"
            "</tr>"
            "</table>"
        )
        blocks.append(
            "<p><b><u>Spiegazione:</u></b> "
            f"{_rich_inline(item['explanation'])}</p>"
        )
    if payload["summary"]:
        blocks.append(f"<p>{_rich_inline(payload['summary'])}</p>")
    return "".join(blocks)


def _rich_rejected(error: Exception) -> bool:
    """True when rich delivery definitely did not happen."""
    if isinstance(error, (AttributeError, TypeError, ValueError)):
        return True
    error_code = getattr(error, "error_code", None)
    return isinstance(error_code, int) and 400 <= error_code < 500


def send_correction(bot, chat_id, payload: dict, send_text) -> None:
    """Send a structured correction, rich first, text fallback.

    ``send_text`` receives the previous stacked HTML layout.  It
    is used only when rich messages are unavailable, too long, or
    definitely rejected; unknown failures propagate rather than
    risking a duplicate correction.
    """
    fallback_text = render_correction_text(payload)
    rich_html = render_correction_rich_html(payload)

    if InputRichMessage is None or len(rich_html) > MAX_RICH_HTML_CHARS:
        send_text(fallback_text)
        return

    try:
        bot.send_rich_message(
            chat_id,
            InputRichMessage(html=rich_html),
        )
    except Exception as e:
        if not _rich_rejected(e):
            raise
        logger.info(
            "Rich correction rejected for chat %s (%s); "
            "falling back to stacked text.",
            chat_id, e,
        )
        send_text(fallback_text)
