"""
Rich /context browser: tabs, pagination, search.

The learning context is two word-list strings (common level
list + personal list, ``German = Italian`` lines). Instead of
dumping both blobs as one copy-paste message, /context parses
the lines and renders one page at a time:

- header with parsed counts for both lists;
- inline tabs Livello <level> / Personali;
- rows as a two-column monospace table (Telegram has no
  native tables: aligned ``<pre>`` block, German | Italian,
  long entries wrapped/truncated), 15 per page;
- ◀ ▶ pagination editing the same browsing message;
- 🔍 Cerca: type a word, regex substring match (query is
  re.escape'd, i.e. ``(.*)query(.*)`` literally) over both
  sides of the current tab, results paginated the same way;
- lines that do not parse as ``word = translation`` are never
  hidden: they paginate after the entries under a raw section.

State: tab/page live in the callback data
(``ctx:<tab>:<page>``); the search step/query live in the DB
wizard row (migration 0018 table, steps ``context_search`` /
``context_results``), so every tap/message can land on either
instance. No in-memory state.
"""
import html
import logging
import math
import re

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from handlers.flashcards import _BULLET_RE, _split_entry
from services.storage import PersonalWordsUnavailableError

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "ctx:"
PAGE_SIZE = 15
SEARCH_STEP = "context_search"
RESULTS_STEP = "context_results"
MAX_QUERY_CHARS = 60

UNAVAILABLE_TEXT = (
    "🔍 La ricerca nel contesto non è ancora disponibile. "
    "Riprova più tardi!"
)


def _esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


# -- Parsing ------------------------------------------------------

def parse_context_lines(text: str | None) -> tuple[list[dict], list[str]]:
    """(entries, raw_lines) from a word-list string.

    Entries keep source order and duplicates (this is a
    browser, not flashcards: nothing is collapsed). Blank
    lines are dropped; anything that does not split into
    ``German = Italian`` (headers, prose, missing side) is
    returned raw so the UI can show it instead of hiding it.
    """
    entries: list[dict] = []
    raw: list[str] = []
    for line in (text or "").splitlines():
        stripped = _BULLET_RE.sub("", line).strip()
        if not stripped:
            continue
        pair = _split_entry(stripped)
        if pair is None:
            raw.append(stripped)
        else:
            german, italian = pair
            entries.append({"german": german, "italian": italian})
    return entries, raw


def search_entries(entries: list[dict], raw: list[str],
                   query: str) -> tuple[list[dict], list[str]]:
    """Regex ``(.*)query(.*)`` match, case-insensitive.

    The query is escaped, so typing ``der.*`` searches those
    literal characters instead of running a user regex.
    Matches either side of an entry, and raw lines too.
    """
    pattern = re.compile(
        "(.*)" + re.escape(query.strip()) + "(.*)",
        re.IGNORECASE | re.DOTALL,
    )
    matched = [
        e for e in entries
        if pattern.match(e["german"]) or pattern.match(e["italian"])
    ]
    matched_raw = [line for line in raw if pattern.match(line)]
    return matched, matched_raw


# -- Data ---------------------------------------------------------

def _lists(storage, chat_id) -> dict:
    """Level + personal word lists, parsed, with the level label.

    The merged context is ``level list`` + optional
    ``"\\n\\nParole personali:\\n" + personal``; the personal
    blob is also readable on its own, so the level part is
    what remains after removing that exact suffix.
    """
    try:
        level = (storage.get_user_level(chat_id) or "A1").upper()
    except Exception:
        level = "A1"
    try:
        personal_text = storage.get_personal_context(chat_id) or ""
    except Exception:
        personal_text = ""
    merged = storage.get_context(chat_id) or ""
    level_text = merged
    if personal_text.strip():
        suffix = "\n\nParole personali:\n" + personal_text.strip()
        if merged.endswith(suffix):
            level_text = merged[: -len(suffix)]
    level_entries, level_raw = parse_context_lines(level_text)
    personal_entries, personal_raw = parse_context_lines(personal_text)
    return {
        "level": level,
        "level_entries": level_entries,
        "level_raw": level_raw,
        "personal_entries": personal_entries,
        "personal_raw": personal_raw,
    }


# -- Rendering ----------------------------------------------------

def _cb(tab: str, page: int) -> str:
    return f"{CALLBACK_PREFIX}{tab}:{page}"


def context_buttons(data: dict, tab: str, page: int, pages: int,
                    query: str | None = None) -> list[list[tuple[str, str]]]:
    """Button rows (text, callback_data) for one browsing page."""
    rows = [[
        (("✅ " if tab == "level" else "") + f"Livello {data['level']}",
         _cb("level", 0)),
        (("✅ " if tab == "personal" else "") + "Personali",
         _cb("personal", 0)),
    ]]
    nav = []
    if page > 0:
        nav.append(("◀", _cb(tab, page - 1)))
    nav.append((f"Pagina {page + 1}/{pages}", _cb(tab, page)))
    if page < pages - 1:
        nav.append(("▶", _cb(tab, page + 1)))
    rows.append(nav)
    if query:
        rows.append([
            ("🔍 Nuova ricerca", f"{CALLBACK_PREFIX}search:{tab}"),
            ("❌ Cancella ricerca", f"{CALLBACK_PREFIX}clear:{tab}"),
        ])
    else:
        rows.append([("🔍 Cerca una parola",
                      f"{CALLBACK_PREFIX}search:{tab}")])
    return rows


def _markup(rows) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(*[
            InlineKeyboardButton(text, callback_data=data)
            for text, data in row
        ])
    return markup



TABLE_WIDTH = 42
GERMAN_MAX = 20


def _truncate(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1].rstrip() + "…"


def _wrap(text: str, width: int) -> list[str]:
    words = " ".join(str(text).split()).split(" ")
    lines, cur = [], ""
    for word in words:
        word = _truncate(word, width)
        if cur and len(cur) + 1 + len(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return lines or [""]


def _table(entries: list[dict]) -> str:
    """Two-column aligned table in a <pre> block (escaped)."""
    width_g = min(GERMAN_MAX, max(
        [len("Tedesco")] + [len(e["german"]) for e in entries]))
    width_i = TABLE_WIDTH - width_g - 3
    rows = [f"{'Tedesco':<{width_g}} | Italiano",
            f"{'-' * width_g}-+-{'-' * width_i}"]
    for e in entries:
        german = _truncate(e["german"], width_g)
        italian_lines = _wrap(e["italian"], width_i)
        rows.append(f"{german:<{width_g}} | {italian_lines[0]}")
        for extra in italian_lines[1:]:
            rows.append(f"{'':<{width_g}} | {extra}")
    return "<pre>" + _esc("\n".join(rows)) + "</pre>"


def render_context(data: dict, tab: str = "level", page: int = 0,
                   query: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    """(HTML text, inline keyboard) for one browsing page."""
    if tab == "personal":
        entries, raw = data["personal_entries"], data["personal_raw"]
    else:
        tab = "level"
        entries, raw = data["level_entries"], data["level_raw"]
    if query:
        entries, raw = search_entries(entries, raw, query)
    items = [("entry", e) for e in entries] + [("raw", r) for r in raw]
    pages = max(1, math.ceil(len(items) / PAGE_SIZE))
    page = min(max(0, page), pages - 1)
    chunk = items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    lines = [
        f"📚 <b>Il tuo contesto · {data['level']}</b>",
        f"{len(data['level_entries'])} parole livello · "
        f"{len(data['personal_entries'])} personali",
    ]
    if query:
        lines.append(
            f"🔍 Risultati per «{_esc(query)}»: "
            f"{len(entries) + len(raw)}"
        )
    lines.append("")
    if not chunk:
        if query:
            lines.append("Nessuna parola corrisponde alla ricerca.")
        elif tab == "personal":
            lines.append(
                "Non hai ancora parole personali.\n"
                "Aggiungile con /parola."
            )
        else:
            lines.append("Il contesto è attualmente vuoto.")
    else:
        page_entries = [item for kind, item in chunk if kind == "entry"]
        page_raw = [item for kind, item in chunk if kind == "raw"]
        if page_entries:
            lines.append(_table(page_entries))
        if page_raw:
            lines.append("⚠️ <i>Righe non riconosciute:</i>")
            lines.append("<pre>" + _esc("\n".join(
                _truncate(r, TABLE_WIDTH) for r in page_raw)) + "</pre>")
    markup = _markup(context_buttons(data, tab, page, pages, query))
    return "\n".join(lines), markup


def _send(bot, chat_id, text, markup, message_id=None):
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id,
                parse_mode="HTML", reply_markup=markup,
            )
            return
        except Exception as e:
            # "message is not modified" and friends: browsing
            # must never go silent, but a fresh copy on every
            # failed edit would spam; only fall back when the
            # edit really failed for another reason.
            if "not modified" in str(e).lower():
                return
            logger.info(
                "Context edit failed for chat %s (%s); sending fresh.",
                chat_id, e,
            )
    bot.send_message(
        chat_id, text, parse_mode="HTML", reply_markup=markup,
    )


# -- Entry points -------------------------------------------------

def send_context(bot, storage, chat_id) -> None:
    """Handles 'context' / /context: rich browser, level tab."""
    try:
        data = _lists(storage, chat_id)
        text, markup = render_context(data, "level", 0)
        _send(bot, chat_id, text, markup)
    except Exception as e:
        logger.error("Error fetching context: %s", e)
        bot.send_message(
            chat_id,
            "⚠️ Errore nel recupero del contesto. Riprova tra poco.",
        )


def _wizard_state(storage, chat_id) -> dict | None:
    try:
        return storage.get_personal_word_wizard(chat_id)
    except PersonalWordsUnavailableError:
        raise
    except Exception as e:
        logger.warning("Context wizard read failed for %s: %s", chat_id, e)
        return None


def handle_context_callback(bot, call, storage) -> None:
    """Tabs / pagination / search buttons (ctx: prefix)."""
    chat_id = call.message.chat.id
    message_id = getattr(call.message, "message_id", None)
    action = (call.data or "")[len(CALLBACK_PREFIX):]
    try:
        if action.startswith("search:"):
            tab = action.split(":", 1)[1]
            if tab not in ("level", "personal"):
                tab = "level"
            try:
                storage.set_personal_word_wizard(
                    chat_id, SEARCH_STEP, {"tab": tab})
            except PersonalWordsUnavailableError:
                bot.answer_callback_query(call.id)
                bot.send_message(chat_id, UNAVAILABLE_TEXT)
                return
            bot.answer_callback_query(call.id)
            bot.send_message(
                chat_id,
                "🔍 Scrivi la parola da cercare (o una parte, "
                "in tedesco o in italiano), oppure "
                "<i>annulla</i> per uscire.",
                parse_mode="HTML",
            )
            return

        if action.startswith("clear:"):
            tab = action.split(":", 1)[1]
            try:
                storage.clear_personal_word_wizard(chat_id)
            except Exception:
                pass
            bot.answer_callback_query(call.id)
            data = _lists(storage, chat_id)
            text, markup = render_context(data, tab, 0)
            _send(bot, chat_id, text, markup, message_id)
            return
        tab, _, page_text = action.partition(":")
        try:
            page = int(page_text)
        except ValueError:
            page = 0
        query = None
        # A search is active when the DB row says so; tab/page
        # taps then paginate the results until the user clears
        # the search or switches tab (tab buttons carry page 0
        # and are also how the search is cleared).
        state = None
        try:
            state = _wizard_state(storage, chat_id)
        except PersonalWordsUnavailableError:
            state = None
        if state and state.get("step") == SEARCH_STEP:
            # Browsing instead of typing abandons the search.
            try:
                storage.clear_personal_word_wizard(chat_id)
            except Exception:
                pass
            state = None
        if state and state.get("step") == RESULTS_STEP \
                and not state.get("expired"):
            data_state = state.get("data") or {}
            if tab == data_state.get("tab"):
                query = data_state.get("query") or None
            else:
                # Switching tab clears the search.
                try:
                    storage.clear_personal_word_wizard(chat_id)
                except Exception:
                    pass
        bot.answer_callback_query(call.id)
        data = _lists(storage, chat_id)
        text, markup = render_context(data, tab, page, query=query)
        _send(bot, chat_id, text, markup, message_id)
    except Exception as e:
        logger.warning("Context callback failed for %s: %s", chat_id, e)
        try:
            bot.answer_callback_query(
                call.id, text="⚠️ Riprova con /context.",
                show_alert=True,
            )
        except Exception:
            pass


def handle_context_search_text(bot, storage, chat_id, text) -> bool:
    """Consumes typed input while a context search is pending.

    Checked before the personal-words wizard: both share the
    DB wizard row, distinguished by step. Returns False when
    no context search is active.
    """
    try:
        state = _wizard_state(storage, chat_id)
    except PersonalWordsUnavailableError:
        return False
    if not state or state.get("step") not in (SEARCH_STEP, RESULTS_STEP):
        return False
    if state.get("expired"):
        try:
            storage.clear_personal_word_wizard(chat_id)
        except Exception:
            pass
        return False
    query = " ".join((text or "").split())
    if query.lower() in ("annulla", "/annulla"):
        try:
            storage.clear_personal_word_wizard(chat_id)
        except Exception:
            pass
        bot.send_message(chat_id, "🔍 Ricerca annullata.")
        return True
    if not query or len(query) > MAX_QUERY_CHARS:
        bot.send_message(
            chat_id,
            "⚠️ Scrivi solo la parola da cercare (o una parte), "
            "oppure <i>annulla</i>.",
            parse_mode="HTML",
        )
        return True
    tab = (state.get("data") or {}).get("tab", "level")
    if tab not in ("level", "personal"):
        tab = "level"
    try:
        storage.set_personal_word_wizard(
            chat_id, RESULTS_STEP, {"tab": tab, "query": query})
        data = _lists(storage, chat_id)
        rendered, markup = render_context(data, tab, 0, query=query)
        _send(bot, chat_id, rendered, markup)
    except Exception as e:
        logger.warning("Context search failed for %s: %s", chat_id, e)
        bot.send_message(
            chat_id,
            "⚠️ Errore nella ricerca. Riprova con /context.",
        )
    return True
