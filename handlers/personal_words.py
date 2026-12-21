"""Personal-words wizard (``/parola`` / ``parola``).

Multi-step add / edit / delete for the user's personal word
list (``users.personal_context``, one single string of
``German = translation`` lines; no row per word). Italian UI,
inline buttons, typed answers for the word/translation/search
steps, ``annulla`` (or the Annulla button) escapes at any step.
Edit/delete are search-first (no paginated list to scroll):
type part of a word, the ``(.*)query(.*)`` matches come back
as buttons; delete removes the chosen line directly, edit
asks first for the right side of ``=`` (translation), then
the left side (German), each with a keep-equal button.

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
MAX_MATCHES = 20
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
    "edit_search", "edit_results", "edit_right", "edit_left",
    "delete_search", "delete_results",
})
_SEARCH_STEPS = ("edit_search", "delete_search")
_RESULTS_STEPS = ("edit_results", "delete_results")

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


def translation_exists(existing: str | None,
                       candidate: str) -> bool:
    """True when ``candidate`` is already one of the translations
    stored after ``=`` (comma/semicolon separated), matched with
    a regex over the whole token, case-insensitive. The
    candidate is escaped, so regex characters in a translation
    (``c++``, ``ecc.``) match literally. A whole-value match
    also counts, for stored translations that themselves
    contain a comma."""
    existing = " ".join((existing or "").split())
    candidate = " ".join((candidate or "").split())
    if not existing or not candidate:
        return False
    if existing.casefold() == candidate.casefold():
        return True
    pattern = re.compile(
        r"(?:^|[,;])\s*" + re.escape(candidate) + r"\s*(?=$|[,;])",
        re.IGNORECASE)
    return bool(pattern.search(existing))


def _translation_tokens(text: str) -> list[str]:
    return [
        token.strip()
        for token in re.split(r"[,;]", text or "")
        if token.strip()
    ]


def classify_add(personal, common, german, translation) -> dict:
    """Decides what adding ``german = translation`` means.

    Checked against both the personal list and the common
    level list (effective entry per list, case-insensitive):

    - ``exists``: every proposed translation token is already
      stored for this word in personal and/or common; nothing
      is written, the user is told the word already exists.
    - ``merge``: the word is in the personal list with a
      different translation; the new translation is appended
      after the ``=``, comma-separated (``A = Ab, Ac``).
    - ``append``: the word is absent, or only in the common
      list with a different translation; ``A = Ab`` is added
      to the personal list.
    """
    personal_entry = find_duplicate(personal, german)
    common_entry = find_duplicate(common, german)
    existing = [
        entry["italian"]
        for entry in (personal_entry, common_entry) if entry
    ]
    missing = [
        token for token in _translation_tokens(translation)
        if not any(translation_exists(value, token)
                   for value in existing)
    ]
    result = {
        "personal_entry": personal_entry,
        "common_entry": common_entry,
        "missing": missing,
    }
    if not missing:
        result["action"] = "exists"
    elif personal_entry:
        result["action"] = "merge"
        result["merged_translation"] = (
            personal_entry["italian"] + ", " + ", ".join(missing))
    else:
        result["action"] = "append"
        result["add_translation"] = ", ".join(missing)
    return result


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


def search_entries(entries: list[dict], query: str) -> list[dict]:
    """Entries whose ``German = translation`` line matches
    ``(.*)query(.*)``, case-insensitive.

    The typed query is escaped, so it is matched literally:
    typing ``der.*`` searches for those characters, it does
    not become a regex the user controls.
    """
    needle = " ".join((query or "").split())
    if not needle:
        return []
    pattern = re.compile(
        r"(.*)" + re.escape(needle) + r"(.*)",
        re.IGNORECASE | re.DOTALL)
    return [
        e for e in entries
        if pattern.match(format_line(e["german"], e["italian"]))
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
    if step in _SEARCH_STEPS:
        mode = "edit" if step == "edit_search" else "delete"
        verb = "modificare" if mode == "edit" else "eliminare"
        icon = "✏️" if mode == "edit" else "🗑"
        return (
            f"{icon} <b>Quale parola vuoi {verb}?</b>\n\n"
            "Scrivi la parola, o anche solo una parte: cerco "
            "tra le tue parole personali e ti mostro i "
            "risultati come pulsanti.\n"
            "Scrivi <i>annulla</i> per uscire.",
            [_MENU_ROW],
        )
    if step == "edit_right":
        return (
            f"✏️ <b>{_esc(data.get('target_german', ''))}</b> = "
            f"{_esc(data.get('target_italian', ''))}\n\n"
            "Scrivi la nuova traduzione in italiano, oppure "
            "mantienila uguale.",
            [[("Mantieni uguale", _cb("keep_right"))],
             [("← Risultati", _cb("back_results")),
              ("❌ Annulla", _cb("cancel"))]],
        )
    if step == "edit_left":
        return (
            f"✏️ <b>{_esc(data.get('target_german', ''))}</b> = "
            f"{_esc(data.get('new_translation', ''))}\n\n"
            "Ora scrivi la nuova parola in tedesco, oppure "
            "mantienila uguale.",
            [[("Mantieni uguale", _cb("keep_left"))],
             _CANCEL_ROW],
        )
    raise ValueError(f"no prompt for step {step!r}")


def _preview_screen(step: str, data: dict):
    german, translation = data["german"], data["translation"]
    if data.get("action") == "merge":
        text = (
            "Questa parola è già nelle tue parole personali:\n\n"
            f"<b>{_esc(format_line(data.get('existing_german', german), data.get('existing_translation', '')))}</b>\n\n"
            "Aggiungo la nuova traduzione a quella esistente:\n\n"
            f"<b>{_esc(format_line(data.get('existing_german', german), data.get('merged_translation', translation)))}</b>")
    elif data.get("common_translation"):
        text = (
            "Questa parola è già nel contesto comune, ma con "
            "una traduzione diversa:\n\n"
            f"<b>{_esc(format_line(data.get('common_german', german), data['common_translation']))}</b>\n\n"
            "La aggiungo alle tue parole personali così:\n\n"
            f"<b>{_esc(format_line(german, data.get('add_translation', translation)))}</b>")
    else:
        text = (
            "Controlla la nuova parola:\n\n"
            f"<b>{_esc(format_line(german, translation))}</b>")
    rows = [[
        ("✅ Salva", _cb("save")),
        ("✏️ Correggi", _cb("fix")),
        ("❌ Annulla", _cb("cancel")),
    ]]
    return text, rows


def _duplicate_screen(data: dict):
    # Only reached by a wizard started before the merge logic
    # shipped (add_duplicate state); saving merges the new
    # translation into the existing personal line.
    text = (
        "⚠️ Questa parola è già nelle tue parole personali:\n\n"
        f"<b>{_esc(format_line(data['existing_german'], data['existing_translation']))}</b>\n\n"
        f"Nuova traduzione proposta: <b>{_esc(data['translation'])}</b>\n\n"
        "La aggiungo a quella esistente, separata da una virgola?"
    )
    rows = [
        [("✅ Aggiungi traduzione", _cb("dup_update"))],
        [("Mantieni esistente", _cb("dup_keep"))],
        _CANCEL_ROW,
    ]
    return text, rows


def _already_exists_text(german, classification) -> str:
    lines = []
    personal_entry = classification.get("personal_entry")
    common_entry = classification.get("common_entry")
    if personal_entry:
        lines.append(
            "nelle tue parole personali: <b>"
            + _esc(format_line(personal_entry["german"],
                               personal_entry["italian"]))
            + "</b>")
    if common_entry:
        lines.append(
            "nel contesto comune: <b>"
            + _esc(format_line(common_entry["german"],
                               common_entry["italian"]))
            + "</b>")
    where = "\n".join(lines) or f"<b>{_esc(german)}</b>"
    return (
        "⚠️ Questa parola esiste già con questa traduzione, "
        f"quindi non l'ho aggiunta di nuovo:\n\n{where}")


def _common_context(storage, chat_id) -> str:
    """Common level word list for the duplicate check.

    Storages without the method (older doubles) read as no
    common list; a real read failure propagates so the wizard
    shows a visible error instead of saving unchecked."""
    getter = getattr(storage, "get_common_context", None)
    if getter is None:
        return ""
    return getter(chat_id) or ""


def _results_token(mode: str, query: str,
                   matches: list[dict]) -> str:
    """Short fingerprint of the rendered matches.

    Selection buttons carry it, so a button from an older
    results message cannot silently select a different word
    than the one shown.
    """
    material = "|".join(
        [mode, query]
        + [f"{m['german']}={m['italian']}" for m in matches]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def _results_screen(step: str, data: dict):
    mode = "edit" if step == "edit_results" else "delete"
    query = str(data.get("query") or "")
    matches = data.get("matches") or []
    token = _results_token(mode, query, matches)
    verb = "modificare" if mode == "edit" else "eliminare"
    icon = "✏️" if mode == "edit" else "🗑"
    text = (
        f"{icon} <b>Risultati per «{_esc(query)}»</b> — "
        f"{len(matches)} parole.\n\n"
        f"Tocca la parola da {verb}, oppure scrivi un'altra "
        "ricerca. Scrivi <i>annulla</i> per uscire."
    )
    rows = []
    for ordinal, entry in enumerate(matches):
        label = format_line(entry["german"], entry["italian"])
        if len(label) > 48:
            label = label[:47] + "…"
        rows.append([(label, _cb(f"sel:{ordinal}:{token}"))])
    rows.append([("🔍 Nuova ricerca", _cb("search_again"))])
    rows.append(_MENU_ROW)
    return text, rows


def _render(bot, storage, chat_id, step, data, message_id=None):
    if step == "menu":
        text, rows = _menu_screen()
    elif step in ("add_word", "add_translation") + _SEARCH_STEPS \
            + ("edit_right", "edit_left"):
        text, rows = _prompt_screen(step, data)
    elif step == "add_preview":
        text, rows = _preview_screen(step, data)
    elif step == "add_duplicate":
        text, rows = _duplicate_screen(data)
    elif step in _RESULTS_STEPS:
        text, rows = _results_screen(step, data)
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


def start_personal_word_edit(bot, storage, chat_id) -> bool:
    """Opens edit search directly (e.g. Modifica in /context)."""
    try:
        _set_state(storage, chat_id, "edit_search", {})
    except Exception as e:
        logger.warning("Personal-word edit start failed for %s: %s", chat_id, e)
        bot.send_message(chat_id, UNAVAILABLE_TEXT)
        return False
    text, rows = _prompt_screen("edit_search", {})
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


def _open_search(bot, storage, chat_id, mode, message_id=None):
    entries = personal_entries(storage.get_personal_context(chat_id))
    if not entries:
        _empty_list_screen(bot, storage, chat_id, message_id)
        return
    step = f"{mode}_search"
    _set_state(storage, chat_id, step, {})
    _render(bot, storage, chat_id, step, {}, message_id)


def _run_search(bot, storage, chat_id, mode, query,
                message_id=None):
    """Searches personal entries; matches become buttons.

    No match / too many matches stay on the search step with a
    visible message asking to refine. Matches (capped at
    MAX_MATCHES) are stored in the DB wizard payload, so the
    selection tap can land on either instance.
    """
    entries = personal_entries(storage.get_personal_context(chat_id))
    matches = search_entries(entries, query)
    search_step = f"{mode}_search"
    if not matches:
        _set_state(storage, chat_id, search_step, {})
        _send(
            bot, chat_id,
            f"🔍 Nessuna parola personale contiene "
            f"«{_esc(query)}».\n\n"
            "Prova con un'altra parola o una parte più corta, "
            "oppure scrivi <i>annulla</i> per uscire.",
            [_MENU_ROW], message_id)
        return
    if len(matches) > MAX_MATCHES:
        _set_state(storage, chat_id, search_step, {})
        _send(
            bot, chat_id,
            f"🔍 «{_esc(query)}» corrisponde a {len(matches)} "
            "parole: troppe da mostrare come pulsanti.\n\n"
            "Scrivi una parte più precisa della parola per "
            "restringere la ricerca, oppure <i>annulla</i>.",
            [_MENU_ROW], message_id)
        return
    step = f"{mode}_results"
    data = {"query": query, "matches": matches}
    _set_state(storage, chat_id, step, data)
    _render(bot, storage, chat_id, step, data, message_id)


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
    if step in ("context_search", "context_results"):
        # Owned by handlers/context_browser.py (shared wizard
        # row); never consume its text here, e.g. after an
        # expired context search fell through.
        return False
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
            common = _common_context(storage, chat_id)
            classification = classify_add(
                personal, common, german, translation)
            if classification["action"] == "exists":
                clear_wizard(storage, chat_id)
                _send(bot, chat_id,
                      _already_exists_text(german, classification))
                return True
            new_data = {
                "german": german,
                "translation": translation,
                "action": classification["action"],
            }
            if classification["personal_entry"]:
                new_data["existing_german"] = (
                    classification["personal_entry"]["german"])
                new_data["existing_translation"] = (
                    classification["personal_entry"]["italian"])
                new_data["merged_translation"] = (
                    classification["merged_translation"])
            if classification["common_entry"]:
                new_data["common_german"] = (
                    classification["common_entry"]["german"])
                new_data["common_translation"] = (
                    classification["common_entry"]["italian"])
                new_data["add_translation"] = (
                    classification.get("add_translation", translation))
            _set_state(storage, chat_id, "add_preview", new_data)
            _render(bot, storage, chat_id, "add_preview", new_data)
            return True
        if step == "edit_right":
            translation, error = validate_entry(
                text, kind="translation")
            if error:
                _send(bot, chat_id,
                      f"⚠️ {error}\n\nScrivi la nuova traduzione, "
                      "mantienila uguale con il pulsante, oppure "
                      "<i>annulla</i> per uscire.",
                      [[("Mantieni uguale", _cb("keep_right"))],
                       _CANCEL_ROW])
                return True
            new_data = dict(data, new_translation=translation)
            _set_state(storage, chat_id, "edit_left", new_data)
            _render(bot, storage, chat_id, "edit_left", new_data)
            return True
        if step == "edit_left":
            german, error = validate_entry(text, kind="german")
            if error:
                _send(bot, chat_id,
                      f"⚠️ {error}\n\nScrivi la nuova parola "
                      "tedesca, mantienila uguale con il "
                      "pulsante, oppure <i>annulla</i>.",
                      [[("Mantieni uguale", _cb("keep_left"))],
                       _CANCEL_ROW])
                return True
            _apply_edit(bot, storage, chat_id, data, german)
            return True
        if step in _SEARCH_STEPS + _RESULTS_STEPS:
            query = " ".join((text or "").split())
            if "\n" in (text or "") or len(query) > MAX_SEARCH_CHARS \
                    or not query:
                _send(bot, chat_id,
                      "⚠️ Scrivi solo la parola da cercare (o una "
                      "parte), oppure <i>annulla</i>.",
                      [_MENU_ROW])
                return True
            mode = "edit" if step.startswith("edit") else "delete"
            _run_search(bot, storage, chat_id, mode, query)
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


def _apply_edit(bot, storage, chat_id, data, new_german,
                message_id=None):
    """Applies the finished edit (both sides decided)."""
    new_translation = data.get("new_translation", "")
    old_line = format_line(
        data.get("target_german", ""), data.get("target_italian", ""))
    if not _line_is_parseable(new_german, new_translation):
        _send(bot, chat_id,
              "⚠️ La parola modificata non è valida. "
              "Ricomincia con /parola.", None, message_id)
        clear_wizard(storage, chat_id)
        return
    personal = storage.get_personal_context(chat_id)
    new_blob = replace_personal_line(
        personal, data.get("line_index"),
        data.get("original_line", ""),
        format_line(new_german, new_translation))
    if new_blob is None:
        clear_wizard(storage, chat_id)
        _send(bot, chat_id,
              "⚠️ La parola non è più nella lista. "
              "Ricomincia con /parola.", None, message_id)
        return
    _save_new_blob(
        bot, storage, chat_id, new_blob,
        f"✅ Tutto ok, parola modificata:\n"
        f"<b>{_esc(old_line)}</b> → "
        f"<b>{_esc(format_line(new_german, new_translation))}</b>",
        message_id)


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
            _open_search(bot, storage, chat_id, action, message_id)
            return True
        if action == "search_again" and step in _RESULTS_STEPS:
            mode = "edit" if step == "edit_results" else "delete"
            _toast(bot, call)
            _open_search(bot, storage, chat_id, mode, message_id)
            return True
        if action == "back_results" and step == "edit_right":
            kept = {k: data[k] for k in ("query", "matches")
                    if k in data}
            _set_state(storage, chat_id, "edit_results", kept)
            _toast(bot, call)
            _render(bot, storage, chat_id, "edit_results",
                    kept, message_id)
            return True
        if action == "keep_right" and step == "edit_right":
            new_data = dict(
                data, new_translation=data.get("target_italian", ""))
            _set_state(storage, chat_id, "edit_left", new_data)
            _toast(bot, call)
            _render(bot, storage, chat_id, "edit_left",
                    new_data, message_id)
            return True
        if action == "keep_left" and step == "edit_left":
            _toast(bot, call)
            _apply_edit(
                bot, storage, chat_id, data,
                data.get("target_german", ""), message_id)
            return True
        if action == "fix" and step == "add_preview":
            _set_state(storage, chat_id, "add_word", {})
            _toast(bot, call)
            _render(bot, storage, chat_id, "add_word", {},
                    message_id)
            return True
        if action == "save" and step == "add_preview":
            german, translation = data["german"], data["translation"]
            if not _line_is_parseable(german, translation):
                _toast(bot, call, "Parola non valida: correggila.")
                return True
            # Re-check at save time: the lists may have changed
            # while previewing (another instance, another chat
            # session), so the preview classification is never
            # trusted for the write itself.
            personal = storage.get_personal_context(chat_id)
            common = _common_context(storage, chat_id)
            classification = classify_add(
                personal, common, german, translation)
            _toast(bot, call)
            if classification["action"] == "exists":
                clear_wizard(storage, chat_id)
                _send(bot, chat_id,
                      _already_exists_text(german, classification),
                      None, message_id)
                return True
            if classification["action"] == "merge":
                entry = classification["personal_entry"]
                merged = classification["merged_translation"]
                if not _line_is_parseable(entry["german"], merged):
                    _send(bot, chat_id,
                          "⚠️ La parola modificata non è valida. "
                          "Ricomincia con /parola.",
                          None, message_id)
                    clear_wizard(storage, chat_id)
                    return True
                new_blob = replace_duplicate_line(
                    personal, entry["german"],
                    format_line(entry["german"], merged))
                if new_blob is None:
                    clear_wizard(storage, chat_id)
                    _send(bot, chat_id,
                          "⚠️ La parola non è più nella lista. "
                          "Ricomincia con /parola.",
                          None, message_id)
                    return True
                _save_new_blob(
                    bot, storage, chat_id, new_blob,
                    "✅ Traduzione aggiunta: "
                    f"<b>{_esc(format_line(entry['german'], merged))}</b>",
                    message_id)
                return True
            add_translation = classification["add_translation"]
            new_blob = append_personal_line(
                personal, format_line(german, add_translation))
            _save_new_blob(
                bot, storage, chat_id, new_blob,
                f"✅ Salvata: <b>{_esc(format_line(german, add_translation))}</b>",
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
            # Wizard started before the merge logic shipped:
            # same classification as a fresh save, so the new
            # translation merges instead of replacing.
            german = data.get("german") or data["existing_german"]
            translation = data["translation"]
            personal = storage.get_personal_context(chat_id)
            common = _common_context(storage, chat_id)
            classification = classify_add(
                personal, common, german, translation)
            _toast(bot, call)
            if classification["action"] == "exists":
                clear_wizard(storage, chat_id)
                _send(bot, chat_id,
                      _already_exists_text(german, classification),
                      None, message_id)
                return True
            if classification["action"] == "merge":
                entry = classification["personal_entry"]
                merged = classification["merged_translation"]
                new_blob = replace_duplicate_line(
                    personal, entry["german"],
                    format_line(entry["german"], merged))
                success = (
                    "✅ Traduzione aggiunta: "
                    f"<b>{_esc(format_line(entry['german'], merged))}</b>")
            else:
                add_translation = classification["add_translation"]
                new_blob = append_personal_line(
                    personal, format_line(german, add_translation))
                success = (
                    "✅ Salvata: "
                    f"<b>{_esc(format_line(german, add_translation))}</b>")
            if new_blob is None:
                clear_wizard(storage, chat_id)
                _send(bot, chat_id,
                      "⚠️ La parola non è più nella lista. "
                      "Ricomincia con /parola.", None, message_id)
                return True
            _save_new_blob(
                bot, storage, chat_id, new_blob, success, message_id)
            return True
        if step in _RESULTS_STEPS:
            mode = "edit" if step == "edit_results" else "delete"
            query = str(data.get("query") or "")
            matches = data.get("matches") or []
            token = _results_token(mode, query, matches)
            parts = action.split(":")
            if len(parts) == 3 and parts[0] == "sel" \
                    and parts[2] == token:
                number = int(parts[1])
                if not 0 <= number < len(matches):
                    _toast(bot, call, STALE_TEXT)
                    return True
                entry = matches[number]
                _toast(bot, call)
                if mode == "delete":
                    # Direct delete, no extra confirmation.
                    personal = storage.get_personal_context(chat_id)
                    new_blob = remove_personal_line(
                        personal, entry.get("line_index"),
                        entry.get("line", ""))
                    if new_blob is None:
                        clear_wizard(storage, chat_id)
                        _send(bot, chat_id,
                              "⚠️ La parola non è più nella "
                              "lista. Ricomincia con /parola.",
                              None, message_id)
                        return True
                    _save_new_blob(
                        bot, storage, chat_id, new_blob,
                        f"🗑 Eliminata: <b>{_esc(format_line(entry['german'], entry['italian']))}</b>",
                        message_id)
                    return True
                target = {
                    "query": query, "matches": matches,
                    "target_german": entry["german"],
                    "target_italian": entry["italian"],
                    "line_index": entry["line_index"],
                    "original_line": entry["line"],
                }
                _set_state(storage, chat_id, "edit_right", target)
                _render(bot, storage, chat_id, "edit_right",
                        target, message_id)
                return True
            # Stale results button: re-render current results.
            _toast(bot, call, STALE_TEXT)
            _render(bot, storage, chat_id, step, data, message_id)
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
