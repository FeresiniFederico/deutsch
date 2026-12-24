"""
Button-driven flashcards (``flashcards`` / ``flashcard``).

Cards are generated deterministically from the learning
context, which is a word list (``German = Italian`` or
``- German \u2014 Italian`` lines, common level list plus the
personal list): parse the lines, sample at random without
replacement, done. No AI request, so a set is instant and
free; the trade-off is no example sentence on the solution.

One card at a time: front (Italian)
visible, solution (German) inside a Telegram spoiler in
the same message, revealed by tapping it -- no backend
call and no Mostra soluzione button (Federico,
2026-12-24). One spoiler per card, so Telegram revealing
every spoiler in a message is not an issue; it cannot be
re-hidden in the same message, and Telegram keeps the
revealed state when a message is edited -- so navigation
sends a FRESH card message and deletes the old one, which
starts with its spoiler hidden again (Federico,
2026-12-24). Navigation,
progress ``x/N``, \U0001f501 Ricomincia and \U0001f195 Nuove flashcards.

The card set is a session: stored in the DB
(``flashcard_sessions``, migration 0013) when the backend
supports it, with an in-process cache as fallback. Buttons
carry only ``fc:<session>:<index>:<revealed>:<action>``.
"""
import html
import logging
import random
import threading
import uuid

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from services.word_list import parse_word_list  # noqa: F401  (re-exported)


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


# Parsing lives in services/word_list.py (shared with the
# traduzione exercise sampler); parse_word_list is re-exported
# above for existing importers.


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
    rows = []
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
    # Solution always present, hidden behind a spoiler:
    # tap reveals it client-side, zero backend calls.
    solution = f"✅ <b>{html.escape(card['back'])}</b>"
    if card.get("example"):
        solution += f"\n<i>{html.escape(card['example'])}</i>"
    lines += [
        "",
        "<i>Pensa alla traduzione, poi tocca la soluzione "
        "nascosta per rivelarla.</i>",
        "",
        f"<tg-spoiler>{solution}</tg-spoiler>",
    ]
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

    Navigation sends a fresh card message and deletes the
    old one: editing in place would keep the spoiler
    revealed on every following card. Stale sessions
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
        # so generate inline on the callback thread. Fresh
        # message + delete old, same as navigation.
        bot.answer_callback_query(call.id, text="🆕 Nuove flashcards")
        start_flashcards(bot, chat_id, storage)
        _delete_quietly(bot, chat_id, message_id)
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
        # Fresh message, not an edit: Telegram remembers a
        # revealed spoiler per message, so editing would
        # show every following solution already revealed.
        # Send first, delete old after: a failed send keeps
        # the current card instead of losing it.
        _send_card(bot, chat_id, session_id, cards,
                   index=index, revealed=revealed)
    except Exception as e:
        logger.warning("Flashcard send failed: %s", e)
        return True
    _delete_quietly(bot, chat_id, message_id)
    return True


def _delete_quietly(bot, chat_id, message_id) -> None:
    """Best-effort delete of the previous card message."""
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as e:
        logger.debug("Flashcard delete skipped: %s", e)
