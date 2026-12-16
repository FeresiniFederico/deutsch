"""
Button-driven flashcards (``flashcards`` / ``flashcard``).

Replaces the old spoiler message: Telegram reveals every spoiler
in a message on the first tap and cannot re-hide them without
leaving the chat, so solutions could not be shown one by one.
Now one card at a time is edited in place:

- front visible, solution hidden until 👁 Mostra soluzione;
- 🙈 Nascondi covers it again immediately;
- ⬅️/➡️ move between cards (solution starts hidden again),
  progress ``x/N``, 🔁 Ricomincia and 🆕 Nuove flashcards.

Gemini is asked for structured JSON
``{"cards": [{"front": ..., "back": ..., "example": ...}]}``
(see ``Prompts.flashcards``); a legacy free-text reply (numbered
prompts with ``<tg-spoiler>`` answers) is still parsed as a
fallback so a model that ignores the format does not break the
command. No spoiler tags are ever sent to Telegram.

The card set is a session: stored in the DB
(``flashcard_sessions``, migration 0013) when the backend
supports it, with an in-process cache as fallback (Sheets
rollback / deploy ahead of the migration). Buttons carry only
``fc:<session>:<index>:<revealed>:<action>`` in callback_data.
"""
import html
import json
import logging
import re
import threading
import uuid

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from prompts.templates import Prompts
from services.telegram_ux import send_chat_action

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "fc:"
MAX_CARDS = 20

# In-process session cache: session_id -> (chat_id, cards).
# Authoritative only when the DB store is unavailable; also
# avoids a DB read per button tap in the common case.
_sessions: dict[str, tuple[object, list[dict]]] = {}
_sessions_lock = threading.Lock()
_MAX_MEMORY_SESSIONS = 200


# -- Parsing ------------------------------------------------------

_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_SPOILER_RE = re.compile(
    r"<tg-spoiler>(.*?)</tg-spoiler>", re.IGNORECASE | re.DOTALL
)
_NUMBERING_RE = re.compile(r"^\s*\d+\s*[.)]\s*")


def _clean(text) -> str:
    if not isinstance(text, str):
        return ""
    return _TAG_RE.sub("", text).strip()


def _normalise_cards(raw_cards) -> list[dict]:
    cards = []
    if not isinstance(raw_cards, list):
        return cards
    for raw in raw_cards:
        if not isinstance(raw, dict):
            continue
        front = _clean(raw.get("front") or raw.get("prompt") or "")
        back = _clean(
            raw.get("back") or raw.get("answer")
            or raw.get("translation") or ""
        )
        example = _clean(raw.get("example") or "")
        if front and back:
            cards.append(
                {"front": front, "back": back, "example": example}
            )
        if len(cards) >= MAX_CARDS:
            break
    return cards


def _parse_json_cards(reply: str) -> list[dict]:
    text = reply.strip()
    # Tolerate a markdown code fence around the JSON.
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = min(
        (i for i in (text.find("{"), text.find("[")) if i >= 0),
        default=-1,
    )
    if start < 0:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = data.get("cards") or data.get("flashcards") or []
    return _normalise_cards(data)


def _parse_legacy_cards(reply: str) -> list[dict]:
    """Fallback: numbered prompt lines + <tg-spoiler> answers."""
    cards = []
    pending_front = ""
    for line in reply.splitlines():
        spoilers = _SPOILER_RE.findall(line)
        visible = _clean(_SPOILER_RE.sub("", line))
        visible = _NUMBERING_RE.sub("", visible).strip(" -–—:")
        if spoilers:
            back = _clean(" ".join(spoilers))
            front = visible or pending_front
            if front and back:
                cards.append(
                    {"front": front, "back": back, "example": ""}
                )
            pending_front = ""
        elif visible:
            pending_front = visible
        if len(cards) >= MAX_CARDS:
            break
    return cards


def parse_flashcards(reply: str | None) -> list[dict]:
    """Cards from a Gemini reply: structured JSON, else legacy."""
    if not reply:
        return []
    return _parse_json_cards(reply) or _parse_legacy_cards(reply)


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
    or the backend has no session store (Sheets rollback).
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

def generate_cards(storage, chat_id, gemini, level=None) -> list[dict]:
    """One Gemini call -> parsed cards ([] when unusable)."""
    context_text = storage.get_context(chat_id)
    if not context_text:
        return []
    prompt = Prompts.flashcards(context_text, level=level)
    return parse_flashcards(gemini.generate_content(prompt))


def start_flashcards(bot, chat_id, storage, gemini, level=None) -> None:
    """Generates a set and sends card 1 with its buttons."""
    try:
        if not storage.get_context(chat_id):
            bot.send_message(
                chat_id,
                "⚠️ Il contesto è vuoto, impossibile generare "
                "le flashcards.",
            )
            return
        send_chat_action(bot, chat_id, "typing")
        cards = generate_cards(storage, chat_id, gemini, level=level)
        if not cards:
            bot.send_message(
                chat_id,
                "⚠️ Non sono riuscito a generare le flashcards. "
                "Riprova tra poco con 'flashcards'.",
            )
            return
        session_id = create_session(storage, chat_id, cards)
        _send_card(bot, chat_id, session_id, cards)
    except Exception as e:
        logger.error("Error generating flashcards: %s", e)
        bot.send_message(
            chat_id,
            "⚠️ Errore durante la creazione delle flashcards. "
            "Riprova tra poco.",
        )


def handle_flashcard_callback(
    bot, call, storage, gemini=None, level=None,
) -> bool:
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
        # New set: generation takes seconds, run it off the
        # callback thread; the old card stays usable meanwhile.
        bot.answer_callback_query(call.id, text="🆕 Genero nuove flashcards…")
        if gemini is not None:
            threading.Thread(
                target=start_flashcards,
                args=(bot, chat_id, storage, gemini),
                kwargs={"level": level},
                daemon=True,
            ).start()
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
