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
- Idle (no mode) shows the 8 pinned home reply buttons
  below the input: Lezioni, the actual level (🎓 A1-C2),
  Traduzione, Conversazione, Contesto, Parola, Flashcards,
  Aiuto. Inside a mode only that mode's buttons show:
  conversation (Chiudi conversazione / Aiuto), traduzione
  ("Nuovo esercizio" / "Traduco dopo"), lezioni (only "Chiudi
  lezioni"). Exiting a mode restores the 8 home buttons --
  the keyboard is never removed. Buttons send their label
  as a normal message; the handler maps labels back via
  :func:`canonical_input`. Legacy labels (Audio, Streak,
  Stop) stay recognised silently for old keyboards.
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
- Deep-link ``/start`` payloads (``website``, ``lezioni_...``, ``ref_...``,
  ``claim_...``) validated against Telegram's start-parameter
  alphabet (``A-Z a-z 0-9 _ -``, max 64 chars). A claim payload
  is only recognised, never redeemed here: granting a paid tier
  needs the future payment-claim flow, not a link parameter.
- Lesson chapters live in handlers/lessons.py (DB-stored,
  migration 0017); the progress-card Lezioni button routes
  there. The only lessons command is ``/lezioni`` (plain
  ``lezioni`` too); ``/lesson`` and ``/lezione`` are gone.
"""
import logging
import re
from dataclasses import dataclass

from telebot.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LinkPreviewOptions,
    ReplyKeyboardMarkup,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- commands

# (command, Italian description) shown in Telegram's command menu.
# Command names: lowercase letters/digits/underscore, max 32 chars.
PUBLIC_COMMANDS = (
    ("start", "Registrati e mostra il benvenuto"),
    ("help", "Mostra i comandi disponibili"),
    ("traduzione", "Nuovo esercizio di traduzione subito"),
    ("lezioni", "Capitoli di lezione con esercizi"),
    ("parola", "Aggiungi, modifica o elimina le tue parole personali"),
    ("progress", "La tua scheda progressi"),
    ("livello", "Cambia il tuo livello di tedesco (A1-C2)"),
    ("word", "Una parola tedesca a caso per il tuo livello"),
    ("audio", "Audio dell'esercizio del giorno"),
    ("text", "Testo di lettura dal contesto attuale"),
    ("flashcards", "Flashcards interattive dal contesto"),
    ("context", "Mostra il contesto di apprendimento"),
    ("streak", "La tua streak di giorni consecutivi"),
    ("conversation", "Conversazione in tedesco con audio"),
    ("stop", "Esci dalla modalità in corso"),
)

# Admin chats additionally see /logs. Display only: the handler
# still checks the DB role value (>= 9999) before answering.
ADMIN_COMMANDS = PUBLIC_COMMANDS + (
    ("logs", "Ultime righe di log del bot (solo admin)"),
    ("warnings", "Warning prompt salvati (solo admin)"),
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

# The 8 pinned home buttons shown in idle. The level button
# displays the user's actual level, so its label is built
# per user in home_keyboard(); every 🎓 <level> label maps
# back to the livello command.
_HOME_LABELS = {
    "📚 Lezioni": "lezioni",
    "✏️ Traduzione": "traduzione",
    "💬 Conversazione": "conversation",
    "📖 Contesto": "context",
    "✨ Parola": "word",
    "🃏 Flashcards": "flashcards",
    "❓ Aiuto": "help",
}
for _lvl in ("A1", "A2", "B1", "B2", "C1", "C2"):
    _HOME_LABELS[f"🎓 {_lvl}"] = "livello"
# Labels from older home keyboards, recognised silently.
_LEGACY_HOME_LABELS = {
    **_HOME_LABELS,
    "🎧 Audio": "audio",
    "🔥 Streak": "streak",
    "⏹ Stop": "stop",
}

CONVERSATION_BUTTONS = (
    ("⏹ Chiudi conversazione", "stop"),
    ("💡 Aiuto", "hint"),
    ("🐢 Più lento", "slow"),
)
# Traduzione mode: discard for a new exercise, or exit to idle.
TRADUZIONE_BUTTONS = (
    ("Nuovo esercizio", "traduzione_new"),
    ("Traduco dopo", "traduzione_exit"),
)
# The one button in lezioni mode: exit to idle. Lesson
# navigation itself is inline buttons + typed answers.
LEZIONI_BUTTONS = (("Chiudi lezioni", "lezioni_exit"),)

_LABEL_TO_COMMAND = dict(_LEGACY_HOME_LABELS)
for _buttons in (CONVERSATION_BUTTONS, TRADUZIONE_BUTTONS,
                 LEZIONI_BUTTONS):
    for _label, _command in _buttons:
        _LABEL_TO_COMMAND[_label] = _command


def canonical_input(text: str, *, in_conversation: bool = False) -> str | None:
    """Maps a reply-keyboard label to its canonical command.

    Returns None when ``text`` is not a keyboard label (or, inside
    conversation mode, not Stop/Hint), so the caller treats it as
    ordinary user text.
    """
    label = (text or "").strip()
    if in_conversation:
        if label == "⏹ Stop":
            return "stop"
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


def home_keyboard(level: str = "A1") -> ReplyKeyboardMarkup:
    """Idle: the 8 pinned home buttons below the input.

    Lezioni / actual level, Traduzione / Conversazione,
    Contesto / Parola, Flashcards / Aiuto. Shown on /start,
    help, and as the LAST markup on every mode exit.
    """
    lvl = str(level or "A1").strip().upper()
    if lvl not in CEFR_LEVELS:
        lvl = "A1"
    return _reply_keyboard(
        [["📚 Lezioni", f"🎓 {lvl}"],
         ["✏️ Traduzione", "💬 Conversazione"],
         ["📖 Contesto", "✨ Parola"],
         ["🃏 Flashcards", "❓ Aiuto"]],
        "Scegli un pulsante o scrivi…",
    )


def conversation_keyboard() -> ReplyKeyboardMarkup:
    """Fixed close button while a conversation is running.

    Persistent + resized and re-sent with every bot message in
    conversation mode. Close full-width; Aiuto / Più lento
    below it.
    """
    return _reply_keyboard(
        [[CONVERSATION_BUTTONS[0][0]],
         [CONVERSATION_BUTTONS[1][0], CONVERSATION_BUTTONS[2][0]]],
        "Rispondi in tedesco…",
    )


def traduzione_keyboard() -> ReplyKeyboardMarkup:
    """Traduzione mode: Nuovo esercizio above Traduco dopo."""
    return _reply_keyboard(
        [[TRADUZIONE_BUTTONS[0][0]], [TRADUZIONE_BUTTONS[1][0]]],
        "Scrivi la tua traduzione…",
    )


def comincia_traduzione_markup() -> InlineKeyboardMarkup:
    """Morning exercise delivered inside another mode.

    Inline (not reply) markup, so the current mode's reply
    keyboard below the input is untouched. The callback is
    the existing ux:traduzione path: tapping it behaves
    exactly like the Traduzione button -- switch mode and
    resend the current unsolved exercise.
    """
    markup = InlineKeyboardMarkup()
    markup.row(InlineKeyboardButton(
        "✏️ Comincia traduzione",
        callback_data=f"{PROGRESS_CALLBACK_PREFIX}traduzione",
    ))
    return markup


def lezioni_keyboard() -> ReplyKeyboardMarkup:
    """Lezioni mode: only the "Chiudi lezioni" exit button."""
    return _reply_keyboard(
        [[LEZIONI_BUTTONS[0][0]]],
        "Scegli un capitolo o scrivi la risposta…",
    )


def keyboard_for_status(status: str, level: str = "A1"):
    """Reply keyboard for a status (idle = 8 home buttons)."""
    status = (status or "").strip().upper()
    if status == "CONVERSATION":
        return conversation_keyboard()
    if status == "TRADUZIONE":
        return traduzione_keyboard()
    if status == "LEZIONI":
        return lezioni_keyboard()
    return home_keyboard(level)


def keyboard_for(storage, chat_id):
    """Mode keyboard for the user's stored status.

    Generic messages (help, level confirmation) carry this so
    idle always shows the 8 home buttons (with the actual
    level) and a mode keeps only its own buttons. Storage
    failure: home keyboard, the safe idle default.
    """
    status = ""
    try:
        value = storage.get_user_status(chat_id)
        if isinstance(value, str):
            status = value
    except Exception:
        pass
    if status.strip().upper() not in (
            "CONVERSATION", "TRADUZIONE", "LEZIONI"):
        try:
            if storage.get_conversation_status(
                    chat_id) == "CONVERSATION":
                status = "CONVERSATION"
        except Exception:
            pass
    level = "A1"
    try:
        value = storage.get_user_level(chat_id)
        if isinstance(value, str) and value.strip():
            level = value
    except Exception:
        pass
    return keyboard_for_status(status, level)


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
    kind: str  # "website" | "lezioni" | "ref" | "claim" | "unknown" | "invalid"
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
    if raw == "website":
        # Landing-page CTA: t.me/<bot>?start=website
        return StartPayload("website", "", raw)
    for prefix, kind in (
        ("lezioni_", "lezioni"),
        ("ref_", "ref"),
        ("claim_", "claim"),
    ):
        if raw.startswith(prefix) and len(raw) > len(prefix):
            return StartPayload(kind, raw[len(prefix):], raw)
    return StartPayload("unknown", raw, raw)


# ------------------------------------------------------------- /start welcome

WEBSITE_URL = "https://144-24-237-80.sslip.io/"


def welcome_link_preview() -> LinkPreviewOptions:
    """Large website preview above the welcome text.

    The URL also appears in the message text (Telegram needs a
    link in the text/entities to attach a preview); the options
    pin which URL is previewed, ask for large media and put the
    preview above the text, like a cover image.
    """
    return LinkPreviewOptions(
        is_disabled=False,
        url=WEBSITE_URL,
        prefer_large_media=True,
        show_above_text=True,
    )


def format_welcome(created: bool, level: str = "A1",
                   streak: int = 0) -> str:
    """Beautiful Italian /start welcome (HTML parse mode)."""
    if created:
        greeting = "👋 <b>Benvenuto!</b>"
        intro = (
            "Ti ho registrato con il piano gratuito. "
            "Imparerai il tedesco un passo alla volta, "
            "direttamente da questa chat."
        )
        level_line = (
            f"🎓 Parti dal livello <b>{level}</b>: "
            "tocca <b>Scegli il livello</b> se vuoi cambiarlo."
        )
    else:
        greeting = "👋 <b>Bentornato!</b>"
        intro = "Il tuo account è già attivo: riprendiamo da dove eri rimasto."
        streak_line = (
            f" · 🔥 streak di {streak} giorni" if streak > 0 else ""
        )
        level_line = f"🎓 Livello <b>{level}</b>{streak_line}"
    return (
        f"{greeting}\n\n"
        f"🇩🇪 {intro}\n\n"
        "☀️ <b>Ogni mattina</b> un esercizio su misura per te, "
        "con correzione immediata.\n"
        "📚 <b>Lezioni</b> per capitoli, con esercizi e "
        "spiegazioni in italiano.\n"
        "💬 <b>Conversazione</b> in tedesco, con audio e "
        "correzione delle tue risposte.\n"
        "🃏 <b>Flashcards</b> e parole personali per fissare "
        "il vocabolario.\n\n"
        f"{level_line}\n\n"
        f"🌐 Scopri di più sul sito: {WEBSITE_URL}\n\n"
        "Tocca un pulsante per iniziare, oppure scrivi "
        "<b>traduzione</b> per un esercizio subito. "
        "Con <b>?</b> vedi tutti i comandi."
    )


def welcome_buttons(created: bool) -> InlineKeyboardMarkup:
    """Inline actions under the welcome (existing ux: callbacks)."""
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(
            "📚 Lezioni",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}lezioni",
        ),
        InlineKeyboardButton(
            "✏️ Traduzione",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}traduzione",
        ),
    )
    markup.row(
        InlineKeyboardButton(
            "💬 Conversazione",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}conversation",
        ),
        InlineKeyboardButton(
            "🎓 Scegli il livello" if created else "🎓 Cambia livello",
            callback_data=f"{PROGRESS_CALLBACK_PREFIX}livello",
        ),
    )
    markup.row(
        InlineKeyboardButton("🌐 Visita il sito", url=WEBSITE_URL),
    )
    return markup


def send_welcome(bot, storage, chat_id, created: bool,
                 message=None) -> bool:
    """Sends the /start welcome + home reply keyboard.

    Telegram allows one reply_markup per message, so the
    welcome carries the inline buttons (and the website link
    preview above the text) and a short follow-up carries
    the 8 pinned home buttons, sent last.
    """
    try:
        level = (storage.get_user_level(chat_id) or "A1").upper()
    except Exception:
        level = "A1"
    if level not in CEFR_LEVELS:
        level = "A1"
    streak = 0
    if not created:
        try:
            streak = int(storage.get_streak(chat_id=chat_id)[0] or 0)
        except Exception:
            streak = 0
    text = format_welcome(created, level=level, streak=streak)
    kwargs = dict(
        parse_mode="HTML",
        reply_markup=welcome_buttons(created),
        link_preview_options=welcome_link_preview(),
    )
    try:
        if message is not None:
            bot.reply_to(message, text, **kwargs)
        else:
            bot.send_message(chat_id, text, **kwargs)
    except Exception as e:
        # Never lose the welcome over preview/markup rejection.
        logger.warning(
            "Welcome send failed for chat %s (%s); plain fallback.",
            chat_id, e,
        )
        bot.send_message(chat_id, text)
    bot.send_message(
        chat_id,
        "👇 Usa i pulsanti qui sotto per iniziare: "
        "lezioni, traduzione, conversazione e altro.",
        reply_markup=home_keyboard(level),
    )
    return True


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
            "✏️ Traduzione", callback_data=f"{PROGRESS_CALLBACK_PREFIX}traduzione",
        ),
        InlineKeyboardButton(
            "📚 Lezioni", callback_data=f"{PROGRESS_CALLBACK_PREFIX}lezioni",
        ),
    )
    markup.row(
        InlineKeyboardButton(
            "📖 Contesto", callback_data=f"{PROGRESS_CALLBACK_PREFIX}context",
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


def _pin_progress_card(bot, chat_id, message_id) -> bool:
    """Pin (or re-pin) an existing card message, silently.

    Pinning a message that is already pinned is harmless;
    any failure is logged. This is how an unpinned-but-alive
    card becomes visible again WITHOUT sending a fresh
    "progressi" message into the chat (Federico's PR #64
    report: a new card message on every mode exit).
    """
    try:
        bot.pin_chat_message(
            chat_id, message_id, disable_notification=True,
        )
        return True
    except Exception as e:
        logger.warning(
            "Pinning progress card for chat %s failed: %s",
            chat_id, e,
        )
        return False


def ensure_progress_card(bot, storage, chat_id) -> bool:
    """Pinned progress card present, current, and pinned.

    Existing card: edit in place + re-pin the SAME message
    id. No new chat message is sent, so mode exit never
    spams a fresh "progressi" card. A fresh card is sent
    only when none exists or the stored one was deleted;
    then it is stored, pinned, and the old pin removed.
    Oracle persists the id (migration 0009); without
    persistent storage the card is edited via the
    in-process cache and not pinned. Failures logged.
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
    old_id = message_id
    if message_id:
        try:
            bot.edit_message_text(
                text, chat_id, message_id,
                parse_mode="HTML", reply_markup=markup,
            )
        except Exception as e:
            if "not modified" not in str(e).lower():
                logger.info(
                    "Progress card edit failed for chat %s (%s); "
                    "sending a fresh card.", chat_id, e,
                )
                message_id = None
        if message_id:
            _progress_card_cache[chat_id] = message_id
            if persistent:
                _pin_progress_card(bot, chat_id, message_id)
            return True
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
    if not new_id:
        return True
    _progress_card_cache[chat_id] = new_id
    if persistent:
        try:
            storage.set_pinned_progress_message_id(chat_id, new_id)
        except Exception as e:
            logger.warning(
                "Could not store pinned progress id for chat "
                "%s (migration 0009 applied?): %s", chat_id, e,
            )
        if _pin_progress_card(bot, chat_id, new_id):
            if old_id and old_id != new_id:
                try:
                    bot.unpin_chat_message(chat_id, old_id)
                except Exception as e:
                    logger.info(
                        "Unpinning old progress card for chat %s "
                        "failed (harmless): %s", chat_id, e,
                    )
    return True


def update_progress_card(bot, storage, chat_id) -> bool:
    """Refresh the pinned card (see ensure_progress_card)."""
    return ensure_progress_card(bot, storage, chat_id)


def restore_progress_card(bot, storage, chat_id) -> bool:
    """Mode-exit restore: same silent ensure, no fresh card.

    Kept as a named entry point for exit paths; behaviour
    is ensure_progress_card -- edit + re-pin the existing
    message, send a new one only if it is gone.
    """
    return ensure_progress_card(bot, storage, chat_id)
