"""Personal-words wizard (``/parola`` / ``parola``).

Multi-step add / edit / delete for the user's personal word
list (``users.personal_context``, one single string of
``German = translation`` lines; no row per word). Italian UI,
inline buttons, typed answers for the word/translation/search
steps, ``annulla`` (or the Annulla button) escapes at any step.

State is DB-backed, one active wizard per chat
(``personal_word_wizard``, migration 0018), so a step started
on one instance can continue on the other: nothing wizard-
related lives in process memory. Deploying ahead of migration
0018 is safe: ``/parola`` answers with a visible Italian
"not available yet" message and typed input is never
intercepted. Entries are parsed with the flashcards parser
(``handlers.flashcards.parse_word_list``), applied per line so
edit/delete can replace/remove exactly one line while
preserving every other line and their order; saved lines are
always ``German = translation`` and verified parseable before
writing.
"""
import hashlib
import logging
import re

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from handlers.flashcards import parse_word_list
from services.storage import PersonalWordsUnavailableError

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "pw:"
PAGE_SIZE = 8
MAX_GERMAN_CHARS = 80
MAX_TRANSLATION_CHARS = 120
MAX_SEARCH_CHARS = 80

UNAVAILABLE_TEXT = (
    "📝 La gestione delle parole personali non è ancora "
    "disponibile. Riprova più tardi!"
)
STALE_TEXT = "Sessione scaduta: scrivi /parola per ricominciare."
CANCELLED_TEXT = "❌ Operazione annullata. Nessuna parola modificata."

STEPS = frozenset({
    "menu",
    "add_word", "add_translation", "add_preview", "add_duplicate",
    "edit_list", "edit_translation", "edit_preview",
    "delete_list", "delete_confirm",
})
_LIST_STEPS = ("edit_list", "delete_list")

# Characters the flashcards parser would strip or split on, so
# they can never round-trip in a saved line.
_FORBIDDEN_RE = re.compile(r"[=<>*_`#]")


# -- Pure helpers (validation / personal-list editing) ------------

def validate_entry(text, *, kind: str):
    """Validates one typed word/translation.

    Returns ``(normalized, None)`` or ``(None, error_it)``.
    Normalized: whitespace collapsed, single line, guaranteed
    to survive ``parse_word_list`` as one side of an entry.
    """
    label = "La parola tedesca" if kind == "german" else "La traduzione"
    raw = text or ""
    if "\n" in raw or "\r" in raw:
        return None, f"{label} deve stare su una sola riga."
    normalized = " ".join(raw.split())
    if not normalized:
        return None, f"{label} non può essere vuota."
    limit = (
        MAX_GERMAN_CHARS if kind == "german"
        else MAX_TRANSLATION_CHARS
    )
    if len(normalized) > limit:
        return None, (
            f"{label} è troppo lunga "
            f"(massimo {limit} caratteri)."
        )
    if "=" in normalized:
        return None, f"{label} non può contenere il carattere '='."
    if _FORBIDDEN_RE.search(normalized):
        return None, (
            f"{label} contiene caratteri non validi "
            "(< > * _ ` #)."
        )
    if not any(ch.isalpha() for ch in normalized):
        return None, f"{label} deve contenere almeno una lettera."
    if not (normalized[0].isalpha() or normalized[0] == "("):
        return None, f"{label} deve iniziare con una lettera."
    if normalized.endswith(":"):
        # A line ending in ':' is a header to the parser and
        # would silently vanish from flashcards/context.
        return None, f"{label} non può finire con ':'."
    return normalized, None


def format_line(german: str, translation: str) -> str:
    return f"{german} = {translation}"


def _line_is_parseable(german: str, translation: str) -> bool:
    parsed = parse_word_list(format_line(german, translation))
    return (
        len(parsed) == 1
        and parsed[0]["back"] == german
        and parsed[0]["front"] == translation
    )


def personal_entries(personal: str | None) -> list[dict]:
    """Parseable entries of the personal blob, in stored order.

    The flashcards parser is applied per line (headers, prose
    and malformed lines are skipped exactly as flashcards skip
    them) so each entry keeps its line index for edit/delete.
    Duplicate German words appear once per stored line here;
    the whole-blob parser (later line wins) decides the
    effective translation, see :func:`find_duplicate`.
    """
    entries = []
    for index, line in enumerate((personal or "").splitlines()):
        parsed = parse_word_list(line)
        if len(parsed) == 1:
            entries.append({
                "line_index": index,
                "line": line,
                "german": parsed[0]["back"],
                "italian": parsed[0]["front"],
            })
    return entries


def find_duplicate(personal: str | None, german: str) -> dict | None:
    """Effective existing entry for ``german`` (case-insensitive).

    Uses the whole-blob flashcards parser, so when the same
    word is stored twice the later line (the one flashcards
    and the context actually use) is the one reported.
    """
    wanted = german.casefold()
    for card in parse_word_list(personal):
        if card["back"].casefold() == wanted:
            return {
                "german": card["back"],
                "italian": card["front"],
            }
    return None


def append_personal_line(personal: str | None, line: str) -> str:
    existing = (personal or "").rstrip("\r\n")
    if not existing.strip():
        return line
    return existing + "\n" + line


def _locate_line(lines: list[str], line_index, original: str):
    """Index of ``original``: stored index first, else search."""
    if isinstance(line_index, int) and 0 <= line_index < len(lines) \
            and lines[line_index] == original:
        return line_index
    for index, line in enumerate(lines):
        if line == original:
            return index
    return None


def replace_personal_line(personal, line_index, original, new_line):
    """Replaces one line, preserving all others and their order.

    Returns the new blob, or None when the original line is no
    longer there (the list changed under the wizard).
    """
    lines = (personal or "").splitlines()
    index = _locate_line(lines, line_index, original)
    if index is None:
        return None
    lines[index] = new_line
    return "\n".join(lines)


def remove_personal_line(personal, line_index, original):
    """Removes one line; None when it is no longer there."""
    lines = (personal or "").splitlines()
    index = _locate_line(lines, line_index, original)
    if index is None:
        return None
    del lines[index]
    result = "\n".join(lines)
    return result if result.strip() else ""


def replace_duplicate_line(personal, german, new_line):
    """Replaces the last (effective) line for ``german``."""
    entries = [
        e for e in personal_entries(personal)
        if e["german"].casefold() == german.casefold()
    ]
    if not entries:
        return None
    last = entries[-1]
    return replace_personal_line(
        personal, last["line_index"], last["line"], new_line,
    )


def filter_entries(entries: list[dict], query: str) -> list[dict]:
    needle = (query or "").strip().casefold()
    if not needle:
        return list(entries)
    return [
        e for e in entries
        if needle in e["german"].casefold()
        or needle in e["italian"].casefold()
    ]


# -- Rendering ------------------------------------------------------

def _markup(rows) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.row(*(
            InlineKeyboardButton(text, callback_data=data)
            for text, data in row
        ))
    return markup


def _cb(action: str) -> str:
    return f"{CALLBACK_PREFIX}{action}"


def _esc(text) -> str:
    """Escapes user words for the HTML screens."""
    return (
        str(text).replace("&", "&amp;")
        .replace("<", "&lt;").replace(">", "&gt;")
    )


_CANCEL_ROW = [("❌ Annulla", _cb("cancel"))]
_MENU_ROW = [("← Menu", _cb("menu")), ("❌ Annulla", _cb("cancel"))]


def _menu_screen():
    text = (
        "📝 <b>Le tue parole personali</b>\n\n"
        "Cosa vuoi fare?"
    )
    rows = [
        [("➕ Aggiungi", _cb("add"))],
        [("✏️ Modifica", _cb("edit"))],
        [("🗑 Elimina", _cb("delete"))],
        _CANCEL_ROW,
    ]
    return text, rows


def _prompt_screen(step: str, data: dict):
    if step == "add_word":
        return (
            "➕ <b>Aggiungi una parola</b>\n\n"
            "Scrivi la parola tedesca (con l'articolo, se è un "
            "nome: es. <i>der Hund</i>).\n"
            "Scrivi <i>annulla</i> per uscire.",
            [_MENU_ROW],
        )
    if step == "add_translation":
        return (
            f"Parola: <b>{_esc(data.get('german', ''))}</b>\n\n"
            "Ora scrivi la traduzione in italiano.\n"
            "Scrivi <i>annulla</i> per uscire.",
            [_MENU_ROW],
        )
    if step == "edit_translation":
        return (
            f"✏️ <b>{_esc(data.get('target_german', ''))}</b> = "
            f"{_esc(data.get('target_italian', ''))}\n\n"
            "Scrivi la nuova traduzione in italiano.\n"
            "Scrivi <i>annulla</i> per uscire.",
            [[("← Indietro", _cb("back")), ("❌ Annulla", _cb("cancel"))]],
        )
    raise ValueError(f"no prompt for step {step!r}")


def _preview_screen(step: str, data: dict):
    if step == "add_preview":
        german, translation = data["german"], data["translation"]
        head = "Controlla la nuova parola:"
    else:  # edit_preview
        german = data["target_german"]
        translation = data["translation"]
        head = "Controlla la modifica:"
    text = f"{head}\n\n<b>{_esc(format_line(german, translation))}</b>"
    rows = [[
        ("✅ Salva", _cb("save")),
        ("✏️ Correggi", _cb("fix")),
        ("❌ Annulla", _cb("cancel")),
    ]]
    return text, rows


def _duplicate_screen(data: dict):
    text = (
        "⚠️ Questa parola è già nelle tue parole personali:\n\n"
        f"<b>{_esc(format_line(data['existing_german'], data['existing_translation']))}</b>\n\n"
        f"Nuova traduzione proposta: <b>{_esc(data['translation'])}</b>\n\n"
        "Vuoi aggiornare la traduzione esistente?"
    )
    rows = [
        [("🔄 Aggiorna traduzione", _cb("dup_update"))],
        [("Mantieni esistente", _cb("dup_keep"))],
        _CANCEL_ROW,
    ]
    return text, rows


def _delete_confirm_screen(data: dict):
    text = (
        "🗑 Eliminare questa parola personale?\n\n"
        f"<b>{_esc(format_line(data['target_german'], data['target_italian']))}</b>"
    )
    rows = [[
        ("🗑 Elimina", _cb("delete_do")),
        ("← Indietro", _cb("back")),
        ("❌ Annulla", _cb("cancel")),
    ]]
    return text, rows


def _list_token(mode: str, query: str, page: int,
                filtered: list[dict]) -> str:
    """Short fingerprint of the rendered list.

    Selection/page buttons carry it, so a button from an older
    list message (before a search or a change to the blob)
    cannot silently select a different word than the one shown.
    """
    material = "|".join(
        [mode, query, str(page)]
        + [f"{e['german']}={e['italian']}" for e in filtered]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def _list_screen(storage, chat_id, step: str, data: dict):
    """(text, rows, page) for an edit/delete list step."""
    mode = "edit" if step == "edit_list" else "delete"
    query = str(data.get("query") or "")
    entries = personal_entries(storage.get_personal_context(chat_id))
    filtered = filter_entries(entries, query)
    pages = max(1, (len(filtered) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, int(data.get("page") or 0)), pages - 1)
    token = _list_token(mode, query, page, filtered)
    verb = "modificare" if mode == "edit" else "eliminare"
    icon = "✏️" if mode == "edit" else "🗑"
    lines = [f"{icon} <b>Scegli la parola da {verb}</b>", ""]
    if query:
        lines.append(f"Ricerca: <i>{_esc(query)}</i> — {len(filtered)} risultati.")
    else:
        lines.append(f"{len(filtered)} parole personali.")
    if pages > 1:
        lines.append(f"Pagina {page + 1}/{pages}.")
    lines.append(
        "\nTocca una parola, oppure scrivi parte della parola "
        "o della traduzione per cercarla. "
        "Scrivi <i>annulla</i> per uscire."
    )
    if not filtered:
        lines.append("\nNessuna parola corrisponde alla ricerca.")
    rows = []
    start = page * PAGE_SIZE
    for ordinal, entry in enumerate(
            filtered[start:start + PAGE_SIZE], start=start):
        label = format_line(entry["german"], entry["italian"])
        if len(label) > 48:
            label = label[:47] + "…"
        rows.append([(label, _cb(f"sel:{ordinal}:{token}"))])
    nav = []
    if page > 0:
        nav.append(("⬅️ Indietro", _cb(f"page:{page - 1}:{token}")))
    if page + 1 < pages:
        nav.append(("Avanti ➡️", _cb(f"page:{page + 1}:{token}")))
    if nav:
        rows.append(nav)
    if query:
        rows.append([("Mostra tutte", _cb("all"))])
    rows.append(_MENU_ROW)
    return "\n".join(lines), rows, page


def _render(bot, storage, chat_id, step, data, message_id=None):
    if step == "menu":
        text, rows = _menu_screen()
    elif step in ("add_word", "add_translation", "edit_translation"):
        text, rows = _prompt_screen(step, data)
    elif step in ("add_preview", "edit_preview"):
        text, rows = _preview_screen(step, data)
    elif step == "add_duplicate":
        text, rows = _duplicate_screen(data)
    elif step == "delete_confirm":
        text, rows = _delete_confirm_screen(data)
    elif step in _LIST_STEPS:
        text, rows, _page = _list_screen(storage, chat_id, step, data)
    else:
        raise ValueError(f"unknown wizard step {step!r}")
    _send(bot, chat_id, text, rows, message_id)


def _send(bot, chat_id, text, rows=None, message_id=None):
    """Sends/edits one HTML screen; plain-text fallback so a
    markup problem can never silence the wizard."""
    markup = _markup(rows) if rows else None
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id,
                parse_mode="HTML", reply_markup=markup)
            return
        except Exception:
            pass  # deleted/too old: send fresh below
    try:
        bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=markup)
    except Exception:
        plain = re.sub(r"</?[bi]>", "", text)
        bot.send_message(chat_id, plain, reply_markup=markup)


# -- State access ---------------------------------------------------

def _get_state(storage, chat_id):
    """Active wizard state dict or None (never raises for shape).

    A missing wizard table (deploy ahead of 0018) reads as "no
    wizard": typed input must fall through to normal handling,
    only /parola reports the feature as unavailable.
    """
    getter = getattr(storage, "get_personal_word_wizard", None)
    if getter is None:
        return None
    try:
        state = getter(chat_id)
    except PersonalWordsUnavailableError:
        return None
    except Exception as e:
        # A storage hiccup must not swallow the message: fall
        # through to normal handling.
        logger.warning(
            "Could not read personal-word wizard for %s: %s",
            chat_id, e)
        return None
    if not isinstance(state, dict):
        return None
    step = state.get("step")
    data = state.get("data")
    if step not in STEPS or not isinstance(data, dict):
        return None
    return {"step": step, "data": data,
            "expired": bool(state.get("expired"))}


def _set_state(storage, chat_id, step, data):
    storage.set_personal_word_wizard(chat_id, step, data)


def clear_wizard(storage, chat_id) -> bool:
    """Best-effort clear (escape commands, /start)."""
    clearer = getattr(storage, "clear_personal_word_wizard", None)
    if clearer is None:
        return False
    try:
        return bool(clearer(chat_id))
    except PersonalWordsUnavailableError:
        return False
    except Exception as e:
        logger.warning(
            "Could not clear personal-word wizard for %s: %s",
            chat_id, e,
        )
        return False


def _claim(storage, chat_id) -> bool:
    """Atomically ends the wizard; True for the winning tap.

    Claiming before the personal-list write means a double tap
    (possibly on two instances) cannot save twice: the second
    tap finds no state and gets the stale message.
    """
    return bool(storage.clear_personal_word_wizard(chat_id))


# -- Entry point ----------------------------------------------------

def start_personal_words(bot, storage, chat_id) -> bool:
    """Opens the wizard menu, replacing any active wizard."""
    try:
        _set_state(storage, chat_id, "menu", {})
    except PersonalWordsUnavailableError:
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    except Exception as e:
        logger.warning(
            "Personal-words wizard start failed for %s: %s",
            chat_id, e,
        )
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    text, rows = _menu_screen()
    _send(bot, chat_id, text, rows)
    return True


def _empty_list_screen(bot, storage, chat_id, message_id=None):
    _set_state(storage, chat_id, "menu", {})
    _send(
        bot, chat_id,
        "📝 Non hai ancora parole personali. "
        "Aggiungi la prima con il pulsante qui sotto.",
        [[("➕ Aggiungi", _cb("add"))], _CANCEL_ROW],
        message_id,
    )


def _open_list(bot, storage, chat_id, mode, message_id=None,
               page=0, query=""):
    entries = personal_entries(storage.get_personal_context(chat_id))
    if not entries:
        _empty_list_screen(bot, storage, chat_id, message_id)
        return
    step = f"{mode}_list"
    data = {"page": page, "query": query}
    _set_state(storage, chat_id, step, data)
    _render(bot, storage, chat_id, step, data,
            message_id)


# -- Typed input ------------------------------------------------------

def handle_personal_word_text(bot, storage, chat_id, text) -> bool:
    """Consumes typed input while a wizard is active.

    Returns False when no wizard is active (or the wizard table
    is missing), so the caller falls through to conversation /
    lesson answers / exercise correction as usual.
    """
    state = _get_state(storage, chat_id)
    if state is None:
        return False
    if state["expired"]:
        # Tell the user once instead of silently treating the
        # text as an exercise solution.
        clear_wizard(storage, chat_id)
        bot.send_message(chat_id, STALE_TEXT)
        return True
    step, data = state["step"], state["data"]
    try:
        if (text or "").strip().lower() in ("annulla", "/annulla"):
            clear_wizard(storage, chat_id)
            bot.send_message(chat_id, CANCELLED_TEXT)
            return True
        if step == "add_word":
            german, error = validate_entry(text, kind="german")
            if error:
                _send(bot, chat_id,
                      f"⚠️ {error}\n\nScrivi la parola tedesca, "
                      "oppure <i>annulla</i> per uscire.",
                      [_MENU_ROW])
                return True
            new_data = {"german": german}
            _set_state(storage, chat_id, "add_translation", new_data)
            _render(bot, storage, chat_id, "add_translation",
                    new_data)
            return True
        if step == "add_translation":
            translation, error = validate_entry(
                text, kind="translation")
            if error:
                _send(bot, chat_id,
                      f"⚠️ {error}\n\nScrivi la traduzione in "
                      "italiano, oppure <i>annulla</i> per uscire.",
                      [_MENU_ROW])
                return True
            german = data.get("german", "")
            personal = storage.get_personal_context(chat_id)
            duplicate = find_duplicate(personal, german)
            if duplicate:
                new_data = {
                    "german": german,
                    "translation": translation,
                    "existing_german": duplicate["german"],
                    "existing_translation": duplicate["italian"],
                }
                _set_state(
                    storage, chat_id, "add_duplicate", new_data)
                _render(bot, storage, chat_id, "add_duplicate",
                        new_data)
            else:
                new_data = {
                    "german": german, "translation": translation}
                _set_state(storage, chat_id, "add_preview", new_data)
                _render(bot, storage, chat_id, "add_preview",
                        new_data)
            return True
        if step == "edit_translation":
            translation, error = validate_entry(
                text, kind="translation")
            if error:
                _send(bot, chat_id,
                      f"⚠️ {error}\n\nScrivi la nuova traduzione, "
                      "oppure <i>annulla</i> per uscire.",
                      [[("← Indietro", _cb("back")),
                        ("❌ Annulla", _cb("cancel"))]])
                return True
            new_data = dict(data, translation=translation)
            _set_state(storage, chat_id, "edit_preview", new_data)
            _render(bot, storage, chat_id, "edit_preview",
                    new_data)
            return True
        if step in _LIST_STEPS:
            query = " ".join((text or "").split())
            if "\n" in (text or "") or len(query) > MAX_SEARCH_CHARS:
                _send(bot, chat_id,
                      "⚠️ Ricerca troppo lunga: scrivi solo parte "
                      "della parola, oppure <i>annulla</i>.",
                      [_MENU_ROW])
                return True
            mode = "edit" if step == "edit_list" else "delete"
            _open_list(bot, storage, chat_id, mode, query=query)
            return True
        # Button-only steps: remind instead of treating the
        # text as an exercise solution.
        _send(bot, chat_id,
              "📝 Tocca uno dei pulsanti qui sotto, oppure "
              "scrivi <i>annulla</i> per uscire.")
        _render(bot, storage, chat_id, step, data)
        return True
    except PersonalWordsUnavailableError:
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return True
    except Exception as e:
        logger.warning(
            "Personal-words wizard text step failed for %s: %s",
            chat_id, e,
        )
        bot.send_message(
            chat_id,
            "⚠️ Qualcosa è andato storto. Riprova, oppure "
            "scrivi annulla e ricomincia con /parola.",
        )
        return True


# -- Button taps ------------------------------------------------------

def _toast(bot, call, text=None):
    try:
        bot.answer_callback_query(call.id, text=text)
    except Exception:
        pass


def _save_new_blob(bot, storage, chat_id, new_blob, success_text,
                   message_id):
    """Claims the wizard, then writes; visible error on failure."""
    if not _claim(storage, chat_id):
        _send(bot, chat_id, STALE_TEXT, None, message_id)
        return
    try:
        storage.set_personal_context(chat_id, new_blob)
    except Exception as e:
        logger.warning(
            "Personal-context write failed for %s: %s", chat_id, e)
        _send(
            bot, chat_id,
            "⚠️ Non sono riuscito a salvare. Riprova con /parola.",
            None, message_id)
        return
    _send(bot, chat_id, success_text, None, message_id)


def handle_personal_word_callback(bot, call, storage) -> bool:
    """Handles one ``pw:`` tap. True when it was ours."""
    data_raw = getattr(call, "data", "") or ""
    if not data_raw.startswith(CALLBACK_PREFIX):
        return False
    chat_id = call.message.chat.id
    message_id = getattr(call.message, "message_id", None)
    action = data_raw[len(CALLBACK_PREFIX):]
    state = _get_state(storage, chat_id)
    if state is None or state["expired"]:
        if state is not None:
            clear_wizard(storage, chat_id)
        _toast(bot, call, STALE_TEXT)
        return True
    step, data = state["step"], state["data"]
    try:
        if action == "cancel":
            clear_wizard(storage, chat_id)
            _toast(bot, call)
            _send(bot, chat_id, CANCELLED_TEXT, None, message_id)
            return True
        if action == "menu":
            _set_state(storage, chat_id, "menu", {})
            _toast(bot, call)
            _render(bot, storage, chat_id, "menu", {}, message_id)
            return True
        if step == "menu" and action == "add":
            _set_state(storage, chat_id, "add_word", {})
            _toast(bot, call)
            _render(bot, storage, chat_id, "add_word", {},
                    message_id)
            return True
        if step == "menu" and action in ("edit", "delete"):
            _toast(bot, call)
            _open_list(bot, storage, chat_id, action, message_id)
            return True
        if action == "back" and step in (
                "edit_translation", "delete_confirm"):
            mode = "edit" if step == "edit_translation" else "delete"
            _toast(bot, call)
            _open_list(
                bot, storage, chat_id, mode, message_id,
                page=int(data.get("page") or 0),
                query=str(data.get("query") or ""),
            )
            return True
        if action == "fix" and step == "add_preview":
            _set_state(storage, chat_id, "add_word", {})
            _toast(bot, call)
            _render(bot, storage, chat_id, "add_word", {},
                    message_id)
            return True
        if action == "fix" and step == "edit_preview":
            kept = {k: v for k, v in data.items()
                    if k != "translation"}
            _set_state(storage, chat_id, "edit_translation", kept)
            _toast(bot, call)
            _render(bot, storage, chat_id, "edit_translation",
                    kept, message_id)
            return True
        if action == "save" and step == "add_preview":
            german, translation = data["german"], data["translation"]
            if not _line_is_parseable(german, translation):
                _toast(bot, call, "Parola non valida: correggila.")
                return True
            personal = storage.get_personal_context(chat_id)
            if find_duplicate(personal, german):
                # Appeared while previewing: re-route to the
                # duplicate choice instead of appending twice.
                duplicate = find_duplicate(personal, german)
                new_data = {
                    "german": german, "translation": translation,
                    "existing_german": duplicate["german"],
                    "existing_translation": duplicate["italian"],
                }
                _set_state(
                    storage, chat_id, "add_duplicate", new_data)
                _toast(bot, call)
                _render(bot, storage, chat_id, "add_duplicate",
                        new_data, message_id)
                return True
            new_blob = append_personal_line(
                personal, format_line(german, translation))
            _toast(bot, call)
            _save_new_blob(
                bot, storage, chat_id, new_blob,
                f"✅ Salvata: <b>{_esc(format_line(german, translation))}</b>",
                message_id)
            return True
        if action == "dup_keep" and step == "add_duplicate":
            clear_wizard(storage, chat_id)
            _toast(bot, call)
            _send(
                bot, chat_id,
                "👌 Mantenuta la parola esistente: "
                f"<b>{_esc(format_line(data['existing_german'], data['existing_translation']))}</b>",
                None, message_id)
            return True
        if action == "dup_update" and step == "add_duplicate":
            german = data["existing_german"]
            translation = data["translation"]
            if not _line_is_parseable(german, translation):
                _toast(bot, call, "Traduzione non valida.")
                return True
            personal = storage.get_personal_context(chat_id)
            new_blob = replace_duplicate_line(
                personal, german, format_line(german, translation))
            if new_blob is None:
                clear_wizard(storage, chat_id)
                _toast(bot, call)
                _send(bot, chat_id,
                      "⚠️ La parola non è più nella lista. "
                      "Ricomincia con /parola.", None, message_id)
                return True
            _toast(bot, call)
            _save_new_blob(
                bot, storage, chat_id, new_blob,
                f"✅ Traduzione aggiornata: "
                f"<b>{_esc(format_line(german, translation))}</b>",
                message_id)
            return True
        if action == "save" and step == "edit_preview":
            german = data["target_german"]
            translation = data["translation"]
            if not _line_is_parseable(german, translation):
                _toast(bot, call, "Traduzione non valida.")
                return True
            personal = storage.get_personal_context(chat_id)
            new_blob = replace_personal_line(
                personal, data.get("line_index"),
                data.get("original_line", ""),
                format_line(german, translation))
            if new_blob is None:
                clear_wizard(storage, chat_id)
                _toast(bot, call)
                _send(bot, chat_id,
                      "⚠️ La parola non è più nella lista. "
                      "Ricomincia con /parola.", None, message_id)
                return True
            _toast(bot, call)
            _save_new_blob(
                bot, storage, chat_id, new_blob,
                f"✅ Modificata: "
                f"<b>{_esc(format_line(german, translation))}</b>",
                message_id)
            return True
        if action == "delete_do" and step == "delete_confirm":
            personal = storage.get_personal_context(chat_id)
            new_blob = remove_personal_line(
                personal, data.get("line_index"),
                data.get("original_line", ""))
            if new_blob is None:
                clear_wizard(storage, chat_id)
                _toast(bot, call)
                _send(bot, chat_id,
                      "⚠️ La parola non è più nella lista. "
                      "Ricomincia con /parola.", None, message_id)
                return True
            _toast(bot, call)
            _save_new_blob(
                bot, storage, chat_id, new_blob,
                f"🗑 Eliminata: <b>{_esc(format_line(data['target_german'], data['target_italian']))}</b>",
                message_id)
            return True
        if step in _LIST_STEPS:
            mode = "edit" if step == "edit_list" else "delete"
            query = str(data.get("query") or "")
            entries = personal_entries(
                storage.get_personal_context(chat_id))
            filtered = filter_entries(entries, query)
            page = int(data.get("page") or 0)
            token = _list_token(mode, query, page, filtered)
            if action == "all":
                _toast(bot, call)
                _open_list(bot, storage, chat_id, mode, message_id)
                return True
            parts = action.split(":")
            if len(parts) == 3 and parts[0] in ("page", "sel") \
                    and parts[2] == token:
                number = int(parts[1])
                _toast(bot, call)
                if parts[0] == "page":
                    _open_list(
                        bot, storage, chat_id, mode, message_id,
                        page=number, query=query)
                    return True
                if not 0 <= number < len(filtered):
                    _send(bot, chat_id, STALE_TEXT, None, message_id)
                    return True
                entry = filtered[number]
                target = {
                    "target_german": entry["german"],
                    "target_italian": entry["italian"],
                    "line_index": entry["line_index"],
                    "original_line": entry["line"],
                    "page": page, "query": query,
                }
                if mode == "edit":
                    _set_state(
                        storage, chat_id, "edit_translation", target)
                    _render(bot, storage, chat_id,
                            "edit_translation",
                            target, message_id)
                else:
                    _set_state(
                        storage, chat_id, "delete_confirm", target)
                    _render(bot, storage, chat_id,
                            "delete_confirm",
                            target, message_id)
                return True
            # Stale list button: re-render the current list.
            _toast(bot, call, STALE_TEXT)
            _render(bot, storage, chat_id, step,
                    data, message_id)
            return True
    except PersonalWordsUnavailableError:
        _toast(bot, call)
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return True
    except Exception as e:
        logger.warning(
            "Personal-words wizard callback %r failed for %s: %s",
            data_raw, chat_id, e,
        )
        _toast(bot, call)
        bot.send_message(
            chat_id,
            "⚠️ Qualcosa è andato storto. Riprova, oppure "
            "annulla e ricomincia con /parola.",
        )
        return True
    _toast(bot, call, STALE_TEXT)
    return True
