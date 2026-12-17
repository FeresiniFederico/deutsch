"""
Button-driven flashcards (``flashcards`` / ``flashcard``).

Cards are generated deterministically from the learning
context, which is a word list (``German = Italian`` or
``- German \u2014 Italian`` lines, common level list plus the
personal list): parse the lines, sample at random without
replacement, done. No AI request, so a set is instant and
free; the trade-off is no example sentence on the solution.

One card at a time is edited in place: front (Italian)
visible, solution (German) hidden until \U0001f441 Mostra soluzione;
\U0001f648 Nascondi covers it again; navigation, progress ``x/N``,
\U0001f501 Ricomincia and \U0001f195 Nuove flashcards. (Spoilers were
rejected: Telegram reveals every spoiler in a message on the
first tap and cannot re-hide them.)

The card set is a session: stored in the DB
(``flashcard_sessions``, migration 0013) when the backend
supports it, with an in-process cache as fallback. Buttons
carry only ``fc:<session>:<index>:<revealed>:<action>``.
"""
import html
import logging
import random
import re
import threading
import uuid

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup


logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "fc:"
MAX_CARDS = 20
DEFAULT_CARDS = 10
MIN_CARDS = 5

# In-process session cache: session_id -> (chat_id, cards).
# Authoritative only when the DB store is unavailable; also
# avoids a DB read per button tap in the common case.
_sessions: dict[str, tuple[object, list[dict]]] = {}
_sessions_lock = threading.Lock()
_MAX_MEMORY_SESSIONS = 200


# -- Parsing ------------------------------------------------------

_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_BULLET_RE = re.compile(r"^\s*(?:[-*\u2022]|\d+\s*[.)])\s*")
# Separator preference: "=" first (personal list, verb principal
# parts keep their hyphens), then em/en dash (common lists),
# then a spaced hyphen. Unspaced hyphens inside words never split.
_SEPARATORS = ("=", "\u2014", "\u2013", " - ")
_MAX_ENTRY_CHARS = 120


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
    """Cards from a word-list context, front=Italian, back=German.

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


def sample_cards(cards: list[dict], count: int = DEFAULT_CARDS,
                 rng: random.Random | None = None) -> list[dict]:
    """Random sample without replacement, shuffled order."""
    rng = rng or random
    return rng.sample(cards, min(count, len(cards)))


# -- Sessions -----------------------------------------------------

def _remember(session_id: str, chat_id, cards: list[dict]) -> None:
    with _sessions_lock:
        _sessions[session_id] = (chat_id, cards)
        while len(_sessions) > _MAX_MEMORY_SESSIONS:
            _sessions.pop(next(iter(_sessions)))


def create_session(storage, chat_id, cards: list[dict]) -> str:
    """Stores the card set, returning its session id.

    DB first (survives restarts); the in-process cache always
    holds a copy so taps keep working if the DB write failed
    or the DB store is unavailable.
    """
    session_id = uuid.uuid4().hex[:16]
    try:
        stored = storage.save_flashcard_session(
            chat_id, session_id, cards,
        )
        if stored:
            session_id = stored
    except Exception as e:
        logger.warning(
            "Could not store flashcard session for chat %s: %s",
            chat_id, e,
        )
    _remember(session_id, chat_id, cards)
    return session_id


def load_session(storage, chat_id, session_id: str) -> list[dict] | None:
    """Cards for ``session_id`` if it belongs to ``chat_id``."""
    with _sessions_lock:
        cached = _sessions.get(session_id)
    if cached is not None:
        owner, cards = cached
        return cards if str(owner) == str(chat_id) else None
    try:
        cards = storage.get_flashcard_session(chat_id, session_id)
    except Exception as e:
        logger.warning(
            "Could not load flashcard session %s: %s", session_id, e,
        )
        return None
    if cards:
        _remember(session_id, chat_id, cards)
    return cards or None


# -- Rendering ----------------------------------------------------

def _data(session_id: str, index: int, revealed: bool, action: str) -> str:
    return (
        f"{CALLBACK_PREFIX}{session_id}:{index}:"
        f"{1 if revealed else 0}:{action}"
    )


def card_buttons(
    session_id: str, index: int, total: int, revealed: bool,
) -> list[list[tuple[str, str]]]:
    """Button rows (text, callback_data) for one card."""
    toggle = (
        ("🙈 Nascondi soluzione", "v") if revealed
        else ("👁 Mostra soluzione", "v")
    )
    rows = [[(toggle[0], _data(session_id, index, revealed, toggle[1]))]]
    nav = []
    if index > 0:
        nav.append(("⬅️ Indietro", _data(session_id, index, revealed, "p")))
    if index + 1 < total:
        nav.append(("Avanti ➡️", _data(session_id, index, revealed, "n")))
    if nav:
        rows.append(nav)
    rows.append([
        ("🔁 Ricomincia", _data(session_id, index, revealed, "r")),
        ("🆕 Nuove flashcards", _data(session_id, index, revealed, "w")),
    ])
    return rows


def _markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        markup.add(
            *(
                InlineKeyboardButton(text, callback_data=data)
                for text, data in row
            )
        )
    return markup


def format_card(
    cards: list[dict], index: int, revealed: bool,
) -> str:
    card = cards[index]
    lines = [
        f"🃏 <b>Flashcard {index + 1}/{len(cards)}</b>",
        "",
        html.escape(card["front"]),
    ]
    if revealed:
        lines += ["", f"✅ <b>{html.escape(card['back'])}</b>"]
        if card.get("example"):
            lines += ["", f"<i>{html.escape(card['example'])}</i>"]
    else:
        lines += ["", "<i>Pensa alla traduzione, poi tocca Mostra soluzione.</i>"]
    return "\n".join(lines)


def _send_card(bot, chat_id, session_id, cards, index=0, revealed=False):
    bot.send_message(
        chat_id,
        format_card(cards, index, revealed),
        parse_mode="HTML",
        reply_markup=_markup(
            card_buttons(session_id, index, len(cards), revealed)
        ),
    )


# -- Command / callback handling ----------------------------------

def generate_cards(storage, chat_id, count: int = DEFAULT_CARDS,
                   rng: random.Random | None = None) -> list[dict]:
    """Instant deterministic set from the word-list context."""
    entries = parse_word_list(storage.get_context(chat_id))
    if len(entries) < MIN_CARDS:
        return []
    return sample_cards(entries, count=count, rng=rng)


def start_flashcards(bot, chat_id, storage) -> None:
    """Samples a set from the context and sends card 1."""
    try:
        cards = generate_cards(storage, chat_id)
        if not cards:
            bot.send_message(
                chat_id,
                "\u26a0\ufe0f Non ci sono abbastanza parole nel contesto "
                "per creare le flashcards (servono almeno "
                f"{MIN_CARDS} voci 'parola = traduzione').",
            )
            return
        session_id = create_session(storage, chat_id, cards)
        _send_card(bot, chat_id, session_id, cards)
    except Exception as e:
        logger.error("Error generating flashcards: %s", e)
        bot.send_message(
            chat_id,
            "\u26a0\ufe0f Errore durante la creazione delle flashcards. "
            "Riprova tra poco.",
        )


def handle_flashcard_callback(bot, call, storage) -> bool:
    """Handles one ``fc:`` button tap. True when it was ours.

    Show/hide and navigation edit the card message in place, so
    a solution can be covered again instantly. Stale sessions
    (expired, another chat's, malformed data) are answered with
    a hint instead of spinning or leaking cards.
    """
    data = getattr(call, "data", "") or ""
    if not data.startswith(CALLBACK_PREFIX):
        return False
    chat_id = call.message.chat.id
    message_id = call.message.message_id
    parts = data[len(CALLBACK_PREFIX):].split(":")
    if len(parts) != 4:
        bot.answer_callback_query(call.id)
        return True
    session_id, index_s, revealed_s, action = parts
    try:
        index = int(index_s)
    except ValueError:
        bot.answer_callback_query(call.id)
        return True
    revealed = revealed_s == "1"

    cards = load_session(storage, chat_id, session_id)
    if not cards:
        bot.answer_callback_query(
            call.id,
            text="Sessione scaduta: scrivi 'flashcards' per "
                 "un nuovo set.",
            show_alert=True,
        )
        return True

    if action == "w":
        # New set is instant (deterministic sampling, no AI),
        # so generate inline on the callback thread.
        bot.answer_callback_query(call.id, text="🆕 Nuove flashcards")
        start_flashcards(bot, chat_id, storage)
        return True

    if action == "v":
        revealed = not revealed
    elif action == "p":
        index, revealed = index - 1, False
    elif action == "n":
        index, revealed = index + 1, False
    elif action == "r":
        index, revealed = 0, False
    else:
        logger.warning("Ignoring unknown flashcard callback %r", data)
        bot.answer_callback_query(call.id)
        return True

    index = max(0, min(index, len(cards) - 1))
    bot.answer_callback_query(call.id)
    try:
        bot.edit_message_text(
            format_card(cards, index, revealed),
            chat_id,
            message_id,
            parse_mode="HTML",
            reply_markup=_markup(
                card_buttons(session_id, index, len(cards), revealed)
            ),
        )
    except Exception as e:
        # e.g. "message is not modified" on a double tap.
        logger.debug("Flashcard edit skipped: %s", e)
    return True
