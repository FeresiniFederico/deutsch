"""Cheap Telegram UX wins: discoverability and guided navigation.

Everything here is best-effort decoration around the existing
learning flows. A failure in a command-menu registration, chat
action, reaction, pin or message effect must never break the
exercise/conversation/correction the user actually asked for, so
the helpers log and return ``False`` instead of raising.

Covered:

- ``setMyCommands`` in Italian (default + all-private-chats
  scopes) plus a per-chat admin scope that also lists ``/logs``,
  and the commands menu button. Scopes only control what the
  menu shows; authorization stays in the handlers (DB role).
- Reply keyboards: a home keyboard (so nobody has to remember
  command words), a conversation keyboard (Stop / Hint) and an
  umlaut keyboard helper for future fill-in-the-blank exercises.
  Buttons send their label as a normal message; the handler maps
  labels back to canonical commands via :func:`canonical_input`.
- Chat actions (``typing`` / ``upload_voice`` /
  ``upload_document``) before slow AI/TTS/PDF work.
- Reactions on correct answers and streak milestones, and
  config-gated message effects for milestones (effect ids are
  client-specific strings we cannot verify here, so they stay
  off until ``TELEGRAM_MESSAGE_EFFECT_ID`` is set on the server).
- A pinned progress card (level, streak, next actions) edited
  in place. Oracle persists the message id in
  ``users.pinned_progress_message_id`` (migration 0009); the
  Without per-user storage for it (deploy ahead of migration
  0009) the card is
  sent unpinned and edited via an in-process cache.
- Deep-link ``/start`` payloads (``lesson_...``, ``ref_...``,
  ``claim_...``) validated against Telegram's start-parameter
  alphabet (``A-Z a-z 0-9 _ -``, max 64 chars). A claim payload
  is only recognised, never redeemed here: granting a paid tier
  needs the future payment-claim flow, not a link parameter.
- A rich lesson-card pilot (HTML with an expandable blockquote
  and a monospace conjugation table) with a plain-text fallback
  when the client/library rejects the markup. This is static
  content, like the demo quiz; DB-stored lessons come later.
"""
import logging
import re
from dataclasses import dataclass

from telebot.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- commands

# (command, Italian description) shown in Telegram's command menu.
# Command names: lowercase letters/digits/underscore, max 32 chars.
PUBLIC_COMMANDS = (
    ("start", "Registrati e mostra il benvenuto"),
    ("help", "Mostra i comandi disponibili"),
    ("ancora", "Nuovo esercizio subito"),
    ("lezione", "Lezione di grammatica con esercizi"),
    ("progress", "La tua scheda progressi"),
    ("livello", "Cambia il tuo livello di tedesco (A1-C2)"),
    ("word", "Una parola tedesca a caso per il tuo livello"),
    ("audio", "Audio dell'esercizio del giorno"),
    ("text", "Testo di lettura dal contesto attuale"),
    ("flashcards", "Flashcards interattive dal contesto"),
    ("context", "Mostra il contesto di apprendimento"),
    ("streak", "La tua streak di giorni consecutivi"),
    ("conversation", "Conversazione in tedesco con audio"),
    ("stop", "Termina la conversazione in corso"),
)

# Admin chats additionally see /logs. Display only: the handler
# still checks the DB role value (>= 9999) before answering.
ADMIN_COMMANDS = PUBLIC_COMMANDS + (
    ("logs", "Ultime righe di log del bot (solo admin)"),
)


def _bot_commands(pairs) -> list:
    commands = []
    for command, description in pairs:
        item = BotCommand(command, description)
        # Explicit attributes: harmless with the real library,
        # and keeps the objects inspectable in tests.
        item.command = command
        item.description = description
        commands.append(item)
    return commands


def _scope(kind: str, chat_id=None):
    """Builds a BotCommandScope, tolerating library version drift."""
    from telebot import types

    cls_name = {
        "default": "BotCommandScopeDefault",
        "all_private_chats": "BotCommandScopeAllPrivateChats",
        "chat": "BotCommandScopeChat",
    }[kind]
    cls = getattr(types, cls_name, None)
    if cls is None:
        # Older pyTelegramBotAPI: the generic scope class.
        return types.BotCommandScope(type=kind, chat_id=chat_id)
    if kind == "chat":
        return cls(chat_id)
    return cls()


def setup_bot_commands(bot, admin_chat_ids=()) -> bool:
    """Registers the Italian command menu + menu button. Best-effort.

    Called at startup (and for a chat when an admin sends
    ``/start``, so a freshly promoted admin gets the admin scope
    without a restart). Any failure is logged and swallowed: the
    bot works exactly as before, just without the menu.
    """
    ok = True
    public = _bot_commands(PUBLIC_COMMANDS)
    admin = _bot_commands(ADMIN_COMMANDS)
    registrations = []
    for scope_kind in ("default", "all_private_chats"):
        registrations.append((public, _scope(scope_kind), None))
        registrations.append((public, _scope(scope_kind), "it"))
    for chat_id in admin_chat_ids or ():
        registrations.append((admin, _scope("chat", chat_id), None))
        registrations.append((admin, _scope("chat", chat_id), "it"))
    for commands, scope, language_code in registrations:
        try:
            bot.set_my_commands(
                commands, scope=scope, language_code=language_code,
            )
        except Exception as e:
            ok = False
            logger.warning(
                "set_my_commands failed (scope=%s lang=%s): %s",
                getattr(scope, "type", scope), language_code, e,
            )
    try:
        from telebot import types

        menu_button_cls = getattr(types, "MenuButtonCommands", None)
        if menu_button_cls is not None:
            try:
                menu_button = menu_button_cls("commands")
            except TypeError:
                menu_button = menu_button_cls()
            bot.set_chat_menu_button(menu_button=menu_button)
    except Exception as e:
        ok = False
        logger.warning("set_chat_menu_button failed: %s", e)
    if ok:
        logger.info(
            "Telegram command menu registered (Italian, %d admin "
            "chat scope(s)).", len(list(admin_chat_ids or ())),
        )
    return ok


def setup_admin_commands(bot, chat_id) -> bool:
    """Registers the admin command scope for one chat. Best-effort."""
    return setup_bot_commands(bot, admin_chat_ids=[chat_id])


# ------------------------------------------------------------ reply keyboards

HOME_BUTTONS = (
    ("📚 Lezione", "lezione"),
    ("✏️ Esercizio", "ancora"),
    ("🎧 Audio", "audio"),
    ("💬 Conversazione", "conversation"),
    ("✨ Parola", "word"),
    ("🃏 Flashcards", "flashcards"),
    ("🔥 Streak", "streak"),
    ("❓ Aiuto", "help"),
)

CONVERSATION_BUTTONS = (
    ("⏹ Stop", "stop"),
    ("💡 Aiuto", "hint"),
)

# Labels that mean the same outside conversation mode. Inside a
# conversation only Stop/Hint are commands; every other label is
# a conversation reply, exactly like the command words today.
_LABEL_TO_COMMAND = {label: command for label, command in HOME_BUTTONS}
_LABEL_TO_COMMAND["⏹ Stop"] = "stop"


def canonical_input(text: str, *, in_conversation: bool = False) -> str | None:
    """Maps a reply-keyboard label to its canonical command.

    Returns None when ``text`` is not a keyboard label (or, inside
    conversation mode, not Stop/Hint), so the caller treats it as
    ordinary user text.
    """
    label = (text or "").strip()
    if in_conversation:
        for button_label, command in CONVERSATION_BUTTONS:
            if label == button_label:
                return command
        return None
    return _LABEL_TO_COMMAND.get(label)


def _reply_keyboard(rows, placeholder: str) -> ReplyKeyboardMarkup:
    markup = ReplyKeyboardMarkup(
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder=placeholder,
    )
    for row in rows:
        markup.row(*[KeyboardButton(label) for label in row])
    return markup


def home_keyboard() -> ReplyKeyboardMarkup:
    """Persistent home navigation, shown after /start and mornings."""
    labels = [label for label, _command in HOME_BUTTONS]
    rows = [labels[i:i + 2] for i in range(0, len(labels), 2)]
    return _reply_keyboard(rows, "Scegli cosa fare, o scrivi la soluzione…")


def conversation_keyboard() -> ReplyKeyboardMarkup:
    """Stop / Hint while a conversation is running."""
    return _reply_keyboard(
        [[label for label, _command in CONVERSATION_BUTTONS]],
        "Rispondi in tedesco…",
    )


def umlaut_keyboard() -> ReplyKeyboardMarkup:
    """ä/ö/ü/ß keys for future fill-in-the-blank answers."""
    return _reply_keyboard(
        [["ä", "ö", "ü", "ß"], ["Ä", "Ö", "Ü"]],
        "Scrivi la risposta…",
    )


# ------------------------------------------------------- actions / reactions

def send_chat_action(bot, chat_id, action: str = "typing") -> bool:
    """Best-effort ``sendChatAction`` before slow work."""
    try:
        bot.send_chat_action(chat_id, action)
        return True
    except Exception as e:
        logger.debug(
            "send_chat_action %s for chat %s failed: %s",
            action, chat_id, e,
        )
        return False


def react(bot, chat_id, message_id, emoji: str = "✅") -> bool:
    """Best-effort emoji reaction on a message.

    Sending a reaction needs no extra webhook update kind;
    listening to user reactions would (``message_reaction``) and
    is deliberately not enabled, so no webhook re-registration
    is needed for this feature.
    """
    if not message_id:
        return False
    try:
        from telebot import types

        reaction_cls = getattr(types, "ReactionTypeEmoji", None)
        if reaction_cls is not None:
            try:
                reaction = [reaction_cls("emoji", emoji)]
            except TypeError:
                reaction = [reaction_cls(emoji=emoji)]
        else:
            reaction = [{"type": "emoji", "emoji": emoji}]
        bot.set_message_reaction(chat_id, message_id, reaction=reaction)
        return True
    except Exception as e:
        logger.debug(
            "set_message_reaction %s on chat %s/%s failed: %s",
            emoji, chat_id, message_id, e,
        )
        return False


def send_milestone(bot, chat_id, text: str, effect_id: str = "") -> bool:
    """Sends a milestone message, with a message effect if configured.

    Message-effect ids are opaque client strings; an unverified
    id would make Telegram reject the message, so effects stay
    off until the operator sets TELEGRAM_MESSAGE_EFFECT_ID to an
    id they have seen work. Even then, a rejected effect falls
    back to the plain message -- the milestone is never lost.
    """
    if effect_id:
        try:
            bot.send_message(chat_id, text, message_effect_id=effect_id)
            return True
        except Exception as e:
            logger.warning(
                "Milestone message effect rejected for chat %s "
                "(%s); sending plain.", chat_id, e,
            )
    try:
        bot.send_message(chat_id, text)
        return True
    except Exception as e:
        logger.warning(
            "Milestone message for chat %s failed: %s", chat_id, e,
        )
        return False


# -------------------------------------------------------------- deep links

_START_PAYLOAD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class StartPayload:
    kind: str  # "lesson" | "ref" | "claim" | "unknown" | "invalid"
    value: str  # payload after the prefix ("" when none/invalid)
    raw: str


def parse_start_payload(text: str) -> StartPayload | None:
    """Parses the payload of ``/start <payload>`` (deep links).

    Returns None for a plain ``/start``. Telegram restricts the
    start parameter to ``A-Z a-z 0-9 _ -`` and 64 characters;
    anything else is reported as ``invalid`` so the handler can
    say so instead of silently ignoring the link.
    """
    parts = (text or "").strip().split()
    if len(parts) < 2 or not parts[0].lower().startswith("/start"):
        return None
    raw = parts[1]
    if not _START_PAYLOAD_RE.match(raw):
        return StartPayload("invalid", "", raw)
    for prefix, kind in (
        ("lesson_", "lesson"),
        ("ref_", "ref"),
        ("claim_", "claim"),
    ):
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return StartPayload(kind, raw[len(prefix):], raw)
    return StartPayload("unknown", raw, raw)


# ----------------------------------------------------------- progress card

PROGRESS_CALLBACK_PREFIX = "ux:"

# In-process fallback for backends without persistent storage
# for the card id: edit the same message while
# the process lives; after a restart a fresh card is sent.
_progress_card_cache: dict = {}


def format_progress_card(level: str, streak: int, max_streak: int,
                         tier: str = "free") -> str:
    plan = "a pagamento" if tier == "paying" else "gratuito"
    streak_line = (
        f"🔥 Streak: {streak} giorni (record {max_streak})"
        if streak > 0 else "🔥 Streak: non ancora iniziata"
    )
    return (
        "📌 <b>La tua scheda progressi</b>\n\n"
        f"🇩🇪 Livello: <b>{level}</b>\n"
        f"{streak_line}\n"
        f"💳 Piano: {plan}\n\n"
        "Prossimo passo: fai l'esercizio di oggi o continua "
        "con una lezione. Tocca un pulsante qui sotto."
    )


def progress_card_buttons() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(
            "✏️ Esercizio", callback_data=f"{PROGRESS_CALLBACK_PREFIX}ancora",
        ),
        InlineKeyboardButton(
            "📚 Lezione", callback_data=f"{PROGRESS_CALLBACK_PREFIX}lezione",
        ),
    )
    markup.row(
        InlineKeyboardButton(
            "🎯 Quiz", callback_data=f"{PROGRESS_CALLBACK_PREFIX}quiz",
        ),
        InlineKeyboardButton(
            "💬 Conversazione",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}conversation",
        ),
    )
    markup.row(
        InlineKeyboardButton(
            "🎓 Cambia livello",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}livello",
        ),
    )
    return markup


# ------------------------------------------------------------- level picker

CEFR_LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")


def format_level_picker(current: str) -> str:
    return (
        "🎓 <b>Il tuo livello di tedesco</b>\n\n"
        f"Livello attuale: <b>{current}</b>\n\n"
        "Tocca un livello per cambiarlo. Esercizi, testi e "
        "conversazione si adatteranno al nuovo livello."
    )


def level_picker_buttons(current: str) -> InlineKeyboardMarkup:
    """CEFR levels, three per row, current marked with ✅."""
    markup = InlineKeyboardMarkup()
    buttons = [
        InlineKeyboardButton(
            f"✅ {level}" if level == current else level,
            callback_data=(
                f"{PROGRESS_CALLBACK_PREFIX}livello:{level}"
            ),
        )
        for level in CEFR_LEVELS
    ]
    for i in range(0, len(buttons), 3):
        markup.row(*buttons[i:i + 3])
    return markup


def send_level_picker(bot, storage, chat_id) -> bool:
    """Sends the level picker as its own message.

    Separate from the pinned progress card so choosing a level
    never overwrites the card; the card is refreshed after a
    change instead.
    """
    try:
        current = (storage.get_user_level(chat_id) or "A1").upper()
    except Exception:
        current = "A1"
    if current not in CEFR_LEVELS:
        current = "A1"
    try:
        bot.send_message(
            chat_id, format_level_picker(current),
            parse_mode="HTML",
            reply_markup=level_picker_buttons(current),
        )
        return True
    except Exception as e:
        logger.warning(
            "Level picker send failed for chat %s: %s", chat_id, e,
        )
    # Never fail silently: plain-text fallback without HTML or
    # inline markup, so the user at least sees the levels and
    # can retry. A picker that displays nothing is the bug
    # this guards against.
    try:
        bot.send_message(
            chat_id,
            f"🎓 Il tuo livello attuale è {current}. "
            "Livelli disponibili: " + ", ".join(CEFR_LEVELS) +
            ". Riprova con /livello tra qualche istante.",
        )
        return True
    except Exception as e:
        logger.warning(
            "Level picker fallback send failed for chat %s: %s",
            chat_id, e,
        )
        return False


def _progress_card_text(storage, chat_id) -> str:
    try:
        level = storage.get_user_level(chat_id) or "A1"
    except Exception:
        level = "A1"
    try:
        streak, max_streak = storage.get_streak(chat_id=chat_id)
    except Exception:
        streak, max_streak = 0, 0
    try:
        tier = storage.get_user_tier(chat_id) or "free"
    except Exception:
        tier = "free"
    return format_progress_card(level, int(streak or 0),
                                int(max_streak or 0), tier)


def send_progress_status(bot, storage, chat_id) -> bool:
    """Sends a fresh status message, every time it is asked.

    This is the /progress command path: always a new message
    with the current level/streak/plan and the action buttons.
    It never pins, never edits the pinned card, and never
    touches the stored pinned message id — the pinned card
    keeps its own lifecycle via update_progress_card (morning
    send, /start, streak, level change).
    """
    try:
        bot.send_message(
            chat_id, _progress_card_text(storage, chat_id),
            parse_mode="HTML", reply_markup=progress_card_buttons(),
        )
        return True
    except Exception as e:
        logger.warning(
            "Progress status send failed for chat %s: %s", chat_id, e,
        )
        return False


def update_progress_card(bot, storage, chat_id) -> bool:
    """Creates or edits-in-place the pinned progress card.

    Oracle: the message id persists in
    ``users.pinned_progress_message_id`` (migration 0009) and the
    card is pinned. Without a persistent id the
    card is sent unpinned and edited via the in-process cache.
    A card the user deleted (edit fails) is recreated. Every
    failure is logged and swallowed.
    """
    text = _progress_card_text(storage, chat_id)
    markup = progress_card_buttons()
    persistent = getattr(storage, "supports_pinned_progress", False) is True
    message_id = None
    if persistent:
        try:
            message_id = storage.get_pinned_progress_message_id(chat_id)
        except Exception as e:
            logger.warning(
                "Could not read pinned progress id for chat %s: %s",
                chat_id, e,
            )
    if not message_id:
        message_id = _progress_card_cache.get(chat_id)
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id,
                parse_mode="HTML", reply_markup=markup,
            )
            _progress_card_cache[chat_id] = message_id
            return True
        except Exception as e:
            # Deleted by the user, too old, or unchanged content
            # ("message is not modified"): recreate below, except
            # that an unchanged card is already correct.
            if "not modified" in str(e).lower():
                return True
            logger.info(
                "Progress card edit failed for chat %s (%s); "
                "sending a fresh card.", chat_id, e,
            )
    try:
        sent = bot.send_message(
            chat_id, text, parse_mode="HTML", reply_markup=markup,
        )
    except Exception as e:
        logger.warning(
            "Progress card send failed for chat %s: %s", chat_id, e,
        )
        return False
    new_id = getattr(sent, "message_id", None)
    if new_id:
        _progress_card_cache[chat_id] = new_id
        if persistent:
            try:
                storage.set_pinned_progress_message_id(chat_id, new_id)
            except Exception as e:
                logger.warning(
                    "Could not store pinned progress id for chat "
                    "%s (migration 0009 applied?): %s", chat_id, e,
                )
            try:
                bot.pin_chat_message(
                    chat_id, new_id, disable_notification=True,
                )
            except Exception as e:
                logger.warning(
                    "Pinning progress card for chat %s failed: %s",
                    chat_id, e,
                )
    return True


# ------------------------------------------------------------- lesson pilot

LESSON_TOPIC = "Perfekt: haben o sein?"

_LESSON_HTML = (
    "📚 <b>Lezione A2 — Perfekt: haben o sein?</b>\n\n"
    "Il Perfekt si forma con <b>haben</b> o <b>sein</b> al "
    "presente + participio passato in fondo alla frase.\n\n"
    "<pre>"
    "ich     habe / bin\n"
    "du      hast / bist\n"
    "er/sie  hat  / ist\n"
    "wir     haben / sind\n"
    "ihr     habt / seid\n"
    "sie/Sie haben / sind"
    "</pre>\n\n"
    "Usa <b>sein</b> con i verbi di movimento e cambio di stato: "
    "<i>gehen, kommen, fahren, aufstehen, bleiben</i>.\n"
    "• <i>Gestern <b>bin</b> ich ins Kino gegangen.</i>\n"
    "• <i>Wir <b>sind</b> nach Zürich gefahren.</i>\n\n"
    "Con quasi tutti gli altri verbi usa <b>haben</b>:\n"
    "• <i>Ich <b>habe</b> einen Kaffee getrunken.</i>\n"
    "• <i>Sie <b>hat</b> das Buch gelesen.</i>\n\n"
    "<blockquote expandable>⚠️ Errore tipico degli italiani: "
    "«ich habe gegangen». In italiano dici «sono andato» — "
    "anche in tedesco serve sein: «ich bin gegangen». "
    "Attenzione anche a «bleiben» (restare): ich bin zu Hause "
    "geblieben, anche se non c'è movimento.</blockquote>\n\n"
    "Pronto a provare? Tocca <b>Quiz</b> per tre domande "
    "deterministiche con spiegazione per ogni risposta."
)

_LESSON_PLAIN = (
    "📚 Lezione A2 — Perfekt: haben o sein?\n\n"
    "Il Perfekt si forma con haben o sein al presente + "
    "participio passato in fondo alla frase.\n\n"
    "ich habe/bin · du hast/bist · er/sie hat/ist · "
    "wir haben/sind · ihr habt/seid · sie/Sie haben/sind\n\n"
    "Usa sein con i verbi di movimento e cambio di stato: "
    "gehen, kommen, fahren, aufstehen, bleiben.\n"
    "• Gestern bin ich ins Kino gegangen.\n"
    "• Wir sind nach Zürich gefahren.\n\n"
    "Con quasi tutti gli altri verbi usa haben:\n"
    "• Ich habe einen Kaffee getrunken.\n"
    "• Sie hat das Buch gelesen.\n\n"
    "Errore tipico: «ich habe gegangen». In italiano dici "
    "«sono andato» — anche in tedesco serve sein: "
    "«ich bin gegangen».\n\n"
    "Pronto a provare? Tocca Quiz per tre domande con "
    "spiegazione per ogni risposta."
)


def lesson_buttons() -> InlineKeyboardMarkup:
    """Lesson card buttons: only Quiz (Federico, 2026-12-16).

    The lesson prototype leads into the exercise series; the
    daily-exercise entry point lives on the home keyboard and
    progress card, not here.
    """
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(
            "🎯 Quiz", callback_data=f"{PROGRESS_CALLBACK_PREFIX}quiz",
        ),
    )
    return markup


def send_lesson_card(bot, chat_id) -> bool:
    """Sends the static rich lesson pilot, plain-text fallback.

    Rich markup (expandable blockquote, monospace table) is
    attempted first; if Telegram or the library rejects it, the
    same lesson goes out as plain text. The lesson is never
    silently lost.
    """
    markup = lesson_buttons()
    try:
        bot.send_message(
            chat_id, _LESSON_HTML, parse_mode="HTML",
            reply_markup=markup,
        )
        return True
    except Exception as e:
        logger.warning(
            "Rich lesson card rejected for chat %s (%s); "
            "plain-text fallback.", chat_id, e,
        )
    try:
        bot.send_message(chat_id, _LESSON_PLAIN, reply_markup=markup)
        return True
    except Exception as e:
        logger.error(
            "Lesson card send failed for chat %s: %s", chat_id, e,
        )
        return False
