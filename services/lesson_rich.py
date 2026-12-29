"""Telegram Rich Message rendering for written lessons.

Stored lesson content remains classic Telegram HTML, so the
classic ``sendMessage`` fallback and the seed format do not
change.  At delivery time this module converts that content to
Rich HTML (Bot API 10.1 ``sendRichMessage``):

- aligned ``<pre>`` paradigms and the older header-plus-bullets
  pseudo-tables (articles, possessives, prepositions, verb
  conjugations, useful words, ...) become native
  bordered/striped tables, as in the daily correction;
- the lesson title and standalone bold section labels become
  headings, bullet runs become lists, separators become rules;
- a ``<pre>`` block that is not an aligned grid (a schema or
  example sentence) stays a preformatted block.

If rich delivery is unavailable or Telegram definitely rejects
it, the caller falls back to the previous chunked classic HTML.
An unknown delivery failure propagates instead of risking a
duplicate lesson.
"""
import html
import logging
import re

try:
    from telebot.types import InputRichMessage
except ImportError:  # Older pyTelegramBotAPI: classic fallback only.
    InputRichMessage = None

logger = logging.getLogger(__name__)

# Telegram rich messages accept at most 32,768 characters.
MAX_RICH_HTML_CHARS = 32_000

_PRE_RE = re.compile(r"<pre>(.*?)</pre>", re.DOTALL)
_BLOCKQUOTE_RE = re.compile(
    r"<blockquote(?:\s+expandable)?>(.*?)</blockquote>", re.DOTALL)
_EQUATION_RE = re.compile(r"^(\S+)\s+\+\s+(\S+)\s+=\s+(\S+)$")
_HEADER_WORDS = {
    "base", "domanda", "genere", "nom.", "prep.", "significato",
    "uso", "articolo", "m./n.", "femm.", "plur.",
    "nominativo", "accusativo", "dativo", "tedesco", "italiano",
    "caso", "combinazione", "esempio", "forma", "ordine",
    "preposizione", "pronome", "verbo",
}


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _table_html(rows: list[list[str]], header: bool) -> str:
    # Callers guarantee a rectangular grid with no empty cells:
    # a table whose columns are created but not populated (the
    # A1 lesson 4 Nominativo/Accusativo bug) must never render.
    width = len(rows[0])
    assert width >= 2
    assert all(len(row) == width and all(cell.strip() for cell in row)
               for row in rows), rows
    parts = ["<table bordered striped>"]
    for index, row in enumerate(rows):
        tag = "th" if header and index == 0 else "td"
        parts.append("<tr>" + "".join(
            f"<{tag}>{_esc(cell)}</{tag}>" for cell in row) + "</tr>")
    parts.append("</table>")
    return "".join(parts)


def _pre_to_rich(block: str) -> str:
    """One aligned ``<pre>`` paradigm as a native table.

    Columns in the seed are separated by two or more spaces.
    Contraction equations (``zu + der = zur``) get an explicit
    header.  Anything that is not a consistent grid stays
    preformatted rather than being mangled into a table.
    """
    lines = [line.rstrip() for line in block.strip("\n").splitlines()
             if line.strip()]
    if not lines:
        return ""
    equations = [_EQUATION_RE.match(line.strip()) for line in lines]
    if all(equations):
        rows = [["Preposizione", "+", "Articolo", "=", "Forma"]]
        rows.extend(
            [match.group(1), "+", match.group(2), "=", match.group(3)]
            for match in equations)
        return _table_html(rows, header=True)
    rows = [re.split(r"\s{2,}", line.strip()) for line in lines]
    # Rectangular only: a row splitting into fewer/more cells
    # than the rest would leave a created column empty or
    # shift values into the wrong column, so it stays <pre>.
    if len(rows) < 2 or len({len(row) for row in rows}) != 1 \
            or len(rows[0]) < 2:
        return f"<pre>{_esc(block.strip())}</pre>"
    if max(len(row) for row in rows) > 20:
        return f"<pre>{_esc(block.strip())}</pre>"
    first = {cell.lower() for cell in rows[0]}
    header = bool(first & _HEADER_WORDS) or "→" in rows[0][-1]
    return _table_html(rows, header=header)


def _plain(cell: str) -> str:
    """Classic inline HTML as plain table-cell text."""
    return html.unescape(re.sub(r"<[^>]+>", "", cell)).strip()


def _bullet_table(lines: list[str]) -> str | None:
    """Header-plus-bullets pseudo-table as a native table.

    Older lessons write paradigms as a header line whose cells
    are separated by ``·`` followed by bullets whose first cell
    ends with a colon and whose remaining cells are also
    separated by ``·`` (the A1 lesson 3 irregular-verb grid is
    the reference shape).  Short ``<i>term</i> — translation``
    bullet runs (useful words) become Tedesco/Italiano tables.
    Example sentences stay lists: they are prose, not grids.
    """
    if len(lines) >= 3 and "·" in lines[0] and all(
            line.startswith("• ") for line in lines[1:]):
        header = [_plain(cell) for cell in lines[0].split("·")]
        rows = [header]
        for line in lines[1:]:
            body = line[2:].strip()
            first, sep, rest = body.partition(":")
            if sep and len(header) > 1:
                cells = [_plain(first)] + [
                    _plain(cell) for cell in rest.split("·")]
            else:
                cells = [_plain(cell) for cell in body.split("·")]
            # Exactly one populated cell per header column.
            # Fewer (lesson 4: transformations crammed into the
            # Nominativo cell, Accusativo left empty) or more
            # (row label plus a full grid, shifting every value
            # one column left) stays a prose list, not a table.
            if len(cells) != len(header) or not all(
                    cell.strip() for cell in cells):
                return None
            rows.append(cells)
        return _table_html(rows, header=True)
    if len(lines) >= 3 and all(
            line.startswith("• ") for line in lines):
        rows = [["Tedesco", "Italiano"]]
        for line in lines:
            match = re.fullmatch(
                r"• <i>([^<]{1,60})</i> — (.+)", line)
            term = match.group(1).rstrip() if match else ""
            if not match or term.removesuffix(
                    "Akk.").removesuffix("Dat.").rstrip().endswith(
                    (".", "?", "!")):
                return None
            rows.append([_plain(match.group(1)),
                         _plain(match.group(2))])
        return _table_html(rows, header=True)
    return None


def _paragraph_html(block: str) -> str:
    """One classic-HTML block as rich heading/list/paragraph."""
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if not lines:
        return ""
    if all(set(line) <= {"━"} for line in lines):
        return "<hr>"
    if set(lines[0]) <= {"━"}:
        return "<hr>" + _paragraph_html("\n".join(lines[1:]))
    if len(lines) == 1:
        line = lines[0]
        title = re.fullmatch(r"(?:📚\s*)?<b>(.+)</b>", line)
        if title and "Lezione" in title.group(1):
            return f"<h2>📚 {title.group(1)}</h2>"
        heading = re.fullmatch(r"(.{0,3}\s*)?<b>(.+)</b>", line)
        if heading:
            prefix = (heading.group(1) or "").strip()
            label = f"{prefix} {heading.group(2)}".strip()
            return f"<h3>{label}</h3>"
    table = _bullet_table(lines)
    if table:
        return table
    if all(line.startswith("• ") for line in lines):
        items = "".join(f"<li>{line[2:]}</li>" for line in lines)
        return f"<ul>{items}</ul>"
    # Mixed block: bullet runs become lists, the rest paragraphs
    # with line breaks preserved (example + translation pairs).
    parts = []
    pending = []

    def flush():
        if pending:
            parts.append("<p>" + "<br>".join(pending) + "</p>")
            pending.clear()

    bullets = []
    bullet_header = []

    def flush_bullets():
        if bullets:
            table = _bullet_table(
                bullet_header + ["• " + item for item in bullets])
            if table:
                parts.append(table)
            else:
                parts.append("<ul>" + "".join(
                    f"<li>{item}</li>" for item in bullets) + "</ul>")
            bullets.clear()
            bullet_header.clear()

    for line in lines:
        if line.startswith("• "):
            if not bullets and pending and "·" in pending[-1]:
                # Header line directly above the bullets, with
                # any label line before it kept as a paragraph.
                bullet_header.append(pending.pop())
            flush()
            bullets.append(line[2:])
        else:
            flush_bullets()
            pending.append(line)
    flush()
    flush_bullets()
    return "".join(parts)


def lesson_rich_html(content: str) -> str:
    """Rich HTML for stored classic-HTML lesson content."""
    placeholders = []

    def stash(rendered: str) -> str:
        placeholders.append(rendered)
        return f"\x00{len(placeholders) - 1}\x00"

    text = _PRE_RE.sub(lambda m: stash(_pre_to_rich(m.group(1))), content)
    text = _BLOCKQUOTE_RE.sub(
        lambda m: stash(
            "<blockquote expandable>"
            + "<br>".join(
                line.strip() for line in m.group(1).splitlines()
                if line.strip())
            + "</blockquote>"),
        text,
    )
    parts = []
    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        marker = re.fullmatch(r"\x00(\d+)\x00", block)
        if marker:
            parts.append(placeholders[int(marker.group(1))])
            continue
        # A stashed table can share a block with a label line.
        segments = re.split(r"(\x00\d+\x00)", block)
        for segment in segments:
            marker = re.fullmatch(r"\x00(\d+)\x00", segment.strip())
            if marker:
                parts.append(placeholders[int(marker.group(1))])
            elif segment.strip():
                parts.append(_paragraph_html(segment))
    return "".join(parts)


def _rich_rejected(error: Exception) -> bool:
    """True when rich delivery definitely did not happen."""
    if isinstance(error, (AttributeError, TypeError, ValueError)):
        return True
    error_code = getattr(error, "error_code", None)
    return isinstance(error_code, int) and 400 <= error_code < 500


def send_lesson_rich(bot, chat_id, content: str, markup) -> bool:
    """Send one lesson as a rich message; True when delivered.

    False means rich delivery is unavailable or was definitely
    rejected (logged) and the caller should send the classic
    chunked HTML.  Unknown failures propagate: Telegram may
    have accepted the rich message, and a classic copy would
    duplicate the whole lesson.
    """
    rich_html = lesson_rich_html(content)
    if InputRichMessage is None:
        logger.warning(
            "Rich lesson unavailable for chat %s: InputRichMessage "
            "missing from pyTelegramBotAPI; classic fallback.",
            chat_id)
        return False
    if len(rich_html) > MAX_RICH_HTML_CHARS:
        logger.warning(
            "Rich lesson too long for chat %s (%s chars); "
            "classic fallback.", chat_id, len(rich_html))
        return False
    try:
        bot.send_rich_message(
            chat_id,
            InputRichMessage(html=rich_html),
            reply_markup=markup,
        )
    except Exception as e:
        if not _rich_rejected(e):
            raise
        logger.warning(
            "Rich lesson rejected for chat %s (%s); "
            "falling back to classic HTML chunks.", chat_id, e)
        return False
    return True
