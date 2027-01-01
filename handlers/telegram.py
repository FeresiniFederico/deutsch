"""
Telegram message and command handlers.
"""
import hashlib
import logging
import threading
from telebot import TeleBot
from telebot.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from config import settings
from prompts.templates import Prompts
from services.storage import (
    CONVERSATION_STATUS,
    LEZIONI_STATUS,
    TRADUZIONE_STATUS,
    StorageService,
)
from handlers.conversation import (
    handle_conversation_hint,
    parse_gemini_json,
    handle_conversation_reply,
    start_conversation,
    stop_conversation,
)
from services.telegram_ux import (
    CEFR_LEVELS,
    PROGRESS_CALLBACK_PREFIX,
    canonical_input,
    keyboard_for,
    lezioni_keyboard,
    parse_start_payload,
    home_keyboard,
    react,
    send_chat_action,
    send_level_picker,
    send_milestone,
    send_progress_status,
    send_welcome,
    setup_admin_commands,
    restore_progress_card,
    traduzione_keyboard,
    update_progress_card,
)
from services.access import AccessService, AccessTier, DbAccessService
from services.payment import PaymentService
from services.gemini import GeminiService
from services.tts import create_audio_buffer
from state import get_streak, format_streak_message, save_last_run_date
from services.warnings import (
    handle_warnings_command,
    is_warnings_command,
    record_warning_if_needed,
)
from services.admin_logs import (
    DEFAULT_RATE_LIMITER,
    handle_logs_command,
    parse_logs_command,
)
from services.correction_format import (
    parse_correction_payload,
    send_correction,
)
from services.exercise_format import (
    exercise_context_text,
    parse_stored_exercise,
    send_exercise,
)
from services.word_of_day import send_manual_word
from handlers.demo_quiz import handle_demo_callback, start_demo_quiz
from handlers.flashcards import (
    CALLBACK_PREFIX as FLASHCARD_CALLBACK_PREFIX,
    handle_flashcard_callback,
    start_flashcards,
)
from handlers.lessons import (
    CALLBACK_PREFIX as LESSON_CALLBACK_PREFIX,
    handle_lesson_callback,
    handle_lesson_text_answer,
    send_lesson_list,
)
from handlers.context_browser import (
    CALLBACK_PREFIX as CONTEXT_CALLBACK_PREFIX,
    handle_context_callback,
    handle_context_search_text,
    send_context,
)
from handlers.personal_words import (
    CALLBACK_PREFIX as PERSONAL_WORD_CALLBACK_PREFIX,
    clear_wizard as clear_personal_word_wizard,
    handle_personal_word_callback,
    handle_personal_word_text,
    start_personal_words,
)

logger = logging.getLogger(__name__)


def _user_level(storage: StorageService, chat_id) -> str | None:
    """User's CEFR level for prompt framing (None = prompt fallback).

    Reads users.level_code (fallback A1).
    A storage failure must not break the command: prompts fall
    back to A1 framing.
    """
    try:
        return storage.get_user_level(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read user level for chat %s: %s", chat_id, e,
        )
        return None


def _mode(storage, chat_id) -> str:
    """Stored mode status ("" = idle). DB-backed, both instances.

    Falls back to the narrow conversation-status read for
    storage doubles that only implement that pair.
    """
    try:
        status = storage.get_user_status(chat_id)
    except Exception:
        status = None
    if isinstance(status, str) and status.strip().upper() in (
            CONVERSATION_STATUS, TRADUZIONE_STATUS, LEZIONI_STATUS):
        return status.strip().upper()
    try:
        if storage.get_conversation_status(
                chat_id) == CONVERSATION_STATUS:
            return CONVERSATION_STATUS
    except Exception as e:
        logger.warning(
            "Could not read mode status for chat %s: %s", chat_id, e,
        )
    return ""


def _leave_other_modes(storage, chat_id, target: str) -> None:
    """Cleans up the mode being left before entering ``target``.

    Leaving conversation clears its history; leaving lezioni
    abandons the active attempt session so typed answers stop
    being consumed. Wizard/context-search state is separate
    (own DB rows) and keeps its precedence either way.
    """
    current = _mode(storage, chat_id)
    try:
        if current == CONVERSATION_STATUS and target != CONVERSATION_STATUS:
            storage.set_conversation_history(chat_id, [])
        # Always abandon a lesson attempt when the target is
        # not lezioni, even if status and session diverged
        # (active session + idle/traduzione status was the bug
        # where a traduzione answer got lesson feedback).
        if target != LEZIONI_STATUS:
            storage.abandon_lesson_sessions(chat_id)
    except Exception as e:
        logger.warning(
            "Mode cleanup %s -> %s for chat %s failed: %s",
            current, target, chat_id, e,
        )


def _set_mode(storage, chat_id, target: str) -> None:
    _leave_other_modes(storage, chat_id, target)
    # Entering/leaving a mode ends any wizard/search overlay:
    # its typed-input precedence must not survive the switch.
    clear_personal_word_wizard(storage, chat_id)
    try:
        setter = getattr(storage, "set_user_status", None)
        if setter is None:
            setter = storage.set_conversation_status
        setter(chat_id, target)
    except Exception as e:
        # Critical, never silent: a failed mode write (e.g.
        # ck_user_status rejecting traduzione/lezioni before
        # migration 0020) leaves the user idle, so their next
        # typed answer gets the practice prompt instead of a
        # correction.
        logger.critical(
            "Could not set mode %r for chat %s: %s",
            target, chat_id, e,
        )
        return
    # Read back: the stored status must match the target, or
    # routing of the next message will not match the view
    # the user was just shown.
    if _mode(storage, chat_id) != target:
        logger.critical(
            "Mode write for chat %s did not stick: wanted %r, "
            "stored %r", chat_id, target, _mode(storage, chat_id),
        )


def exit_to_idle(bot, storage, chat_id, text: str) -> None:
    """Exit button: empty status, 8 home buttons restored.

    The pinned card is ensured silently FIRST (edit + re-pin
    the existing message; a fresh card only if it was
    deleted -- no "progressi" message on exit), then ONE
    exit message carrying the 8 pinned home buttons is sent
    LAST. The keyboard is never removed: idle = home
    buttons below the input.
    """
    _set_mode(storage, chat_id, "")
    restore_progress_card(bot, storage, chat_id)
    bot.send_message(
        chat_id, text,
        reply_markup=home_keyboard(_user_level(storage, chat_id)),
    )


def enter_traduzione(bot, storage, chat_id, ack: str) -> None:
    """Traduzione mode + only "Traduco dopo" below the keyboard."""
    _set_mode(storage, chat_id, TRADUZIONE_STATUS)
    bot.send_message(
        chat_id, ack, reply_markup=traduzione_keyboard(),
    )


def start_traduzione(bot, storage, chat_id, trigger_fn,
                     force_new: bool = False) -> None:
    """Enter traduzione: resend unsolved exercise, else next.

    /traduzione re-sends the last sent exercise while it is
    unsolved; only a solved/discarded exercise (cleared by
    the correction path or Nuovo esercizio) advances to the
    ready next one via trigger_fn (which replenishes).
    """
    current = ""
    if not force_new:
        try:
            raw = storage.get_exercise(chat_id)
            current = raw.strip() if isinstance(raw, str) else ""
        except Exception as e:
            logger.warning(
                "Could not read current exercise for chat %s: %s",
                chat_id, e,
            )
    if current:
        _set_mode(storage, chat_id, TRADUZIONE_STATUS)
        payload = parse_stored_exercise(current)
        if payload:
            send_exercise(
                bot,
                chat_id,
                payload,
                intro="✏️ Ecco di nuovo l'esercizio da tradurre:\n\n🌅",
                footer=(
                    "✍️ Rispondi con la tua soluzione e te la "
                    "correggo. Nuovo esercizio lo scarta; "
                    "Traduco dopo esce."
                ),
                reply_markup=traduzione_keyboard(),
            )
        else:
            bot.send_message(
                chat_id,
                "✏️ Ecco di nuovo l'esercizio da tradurre:\n\n"
                f"🌅 {current}\n\n"
                "✍️ Rispondi con la tua soluzione e te la correggo. "
                "Nuovo esercizio lo scarta; Traduco dopo esce.",
                reply_markup=traduzione_keyboard(),
            )
        return
    enter_traduzione(
        bot, storage, chat_id,
        "🔄 traduzione: avvio un nuovo esercizio...",
    )
    threading.Thread(
        target=trigger_fn, args=(chat_id, False), daemon=True,
    ).start()


def enter_lezioni(bot, storage, chat_id) -> None:
    """Lezioni mode: exit keyboard appears, then chapter list.

    The chapter list carries inline buttons, so the reply
    keyboard needs its own message first; it then stays pinned
    below while chapters/exercises run on inline buttons and
    typed answers. If lessons are unavailable, fall back to
    idle with the 8 home buttons again -- never stuck in a
    mode with nothing to do.
    """
    _set_mode(storage, chat_id, LEZIONI_STATUS)
    # Always (re)send the exit keyboard on entry, replacing
    # the home buttons while in lezioni mode.
    bot.send_message(
        chat_id,
        "📚 Modalità lezioni. Tocca Chiudi lezioni "
        "quando vuoi uscire.",
        reply_markup=lezioni_keyboard(),
    )
    if not send_lesson_list(bot, storage, chat_id):
        exit_to_idle(
            bot, storage, chat_id,
            "📚 Lezioni non disponibili ora.",
        )


def handle_level_change(bot, storage, chat_id, level, message_id=None):
    """Applies a level picked from the inline picker.

    Validates against the CEFR whitelist, stores the new
    ``users.level_code``, clears the ready next exercise/text
    (they were generated at the old level; the next request
    regenerates synchronously at the new level and async
    replenishment resumes from there), confirms in Italian by
    editing the picker message when possible, and refreshes
    the pinned progress card. Returns True when applied.
    """
    level = str(level or "").strip().upper()
    if level not in CEFR_LEVELS:
        logger.warning(
            "Ignoring invalid level %r from chat %s", level, chat_id,
        )
        return False
    current = (_user_level(storage, chat_id) or "A1").upper()
    if level == current:
        text = f"🎓 Sei già al livello {level}."
    else:
        storage.set_user_level(chat_id, level)
        try:
            storage.abandon_lesson_sessions(chat_id)
        except Exception as e:
            logger.warning(
                "Abandon lesson session after level change "
                "failed for chat %s: %s", chat_id, e,
            )
        for clear in ("clear_next_exercise", "clear_next_text"):
            try:
                getattr(storage, clear)(chat_id)
            except Exception as e:
                logger.warning(
                    "%s after level change failed for chat %s: %s",
                    clear, chat_id, e,
                )
        text = (
            f"✅ Livello aggiornato: {current} → {level}.\n"
            "I prossimi esercizi, testi e conversazioni saranno "
            f"adattati al livello {level}."
        )
    # Card first: the confirmation (carrying the mode
    # keyboard) must be the last markup the client gets.
    update_progress_card(bot, storage, chat_id)
    edited = False
    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id)
            edited = True
        except Exception as e:
            logger.info(
                "Level confirmation edit failed for chat %s (%s); "
                "sending fresh.", chat_id, e,
            )
    if not edited:
        bot.send_message(chat_id, text, reply_markup=keyboard_for(storage, chat_id))
    elif level != current:
        # Edited confirmation carries no reply keyboard, so
        # refresh it last: the home 🎓 button must show the
        # new actual level (mode keyboard inside a mode).
        bot.send_message(
            chat_id, f"🎓 Livello: {level}",
            reply_markup=keyboard_for(storage, chat_id),
        )
    return True

# Inputs recognised by on_text_message, as (input, description) pairs.
# The "?" help reply is built from this list, so keep it in sync with
# the dispatch branches in register_handlers below.
SUPPORTED_INPUTS = (
    ("/start", "Registrati (piano gratuito) e mostra il benvenuto"),
    ("?", "Mostra questo elenco dei comandi disponibili"),
    ("traduzione", "Avvia manualmente un nuovo esercizio di traduzione"),
    ("/lezioni", "Capitoli di lezione del tuo livello, con esercizi"),
    ("/parola", "Aggiungi, modifica o elimina le tue parole personali"),
    ("progress", "Mostra il tuo stato attuale (livello, streak, piano)"),
    ("livello", "Cambia il tuo livello di tedesco (A1-C2)"),
    ("word", "Una parola tedesca a caso per il tuo livello, con etimologia ed esempi"),
    ("audio", "Genera l'audio dell'esercizio del giorno"),
    ("context", "Mostra il contesto attuale di apprendimento"),
    ("streak", "Mostra la tua streak di giorni consecutivi"),
    ("text", "Genera un testo di lettura dal contesto attuale"),
    ("flashcards", "Genera flashcards interattive dal contesto attuale"),
    ("test pay", "Funzione di prova riservata ai clienti con piano a pagamento"),
    ("conversation", "Avvia una conversazione in tedesco con una persona finta (audio + testo nascosto)"),
    ("stop", "Esci dalla modalità in corso (conversazione, traduzione, lezioni)"),
)


def format_supported_inputs() -> str:
    """Builds the help message listing every input the bot supports."""
    lines = ["❓ Comandi disponibili:", ""]
    for cmd, description in SUPPORTED_INPUTS:
        lines.append(f"• {cmd} — {description}")
    lines.append("")
    lines.append(
        "✍️ In modalità traduzione, il testo che scrivi è la "
        "soluzione all'esercizio e viene corretto. In modalità "
        "conversazione, invece, ogni messaggio è una risposta "
        "nella conversazione. Fuori da ogni modalità, un testo "
        "libero non viene corretto: ti propongo di fare pratica. "
        "Ogni modalità ha il suo pulsante di uscita sotto la "
        "tastiera (Traduco dopo, Chiudi lezioni, Chiudi "
        "conversazione); fuori dalle modalità ci sono gli 8 "
        "pulsanti fissati in basso."
    )
    return "\n".join(lines)


def handle_help_command(bot: TeleBot, chat_id: int | str,
                        storage=None) -> None:
    """Handles '?' request: sends the list of supported inputs."""
    markup = (keyboard_for(storage, chat_id)
              if storage is not None else home_keyboard())
    bot.send_message(
        chat_id, format_supported_inputs(),
        reply_markup=markup,
    )


def send_long_message(bot: TeleBot, chat_id: int | str, text: str, max_len: int = 4000, parse_mode: str | None = None) -> None:
    """Splits long text messages along newline boundaries to fit Telegram limits."""
    if not text:
        return

    def _send_chunk(chunk_text: str) -> None:
        if parse_mode is not None:
            try:
                bot.send_message(chat_id, chunk_text, parse_mode=parse_mode)
            except Exception as e:
                logger.warning(
                    "Failed sending message with parse_mode=%s (%s); falling back to plain text.",
                    parse_mode,
                    e,
                )
                bot.send_message(chat_id, e)
                bot.send_message(chat_id, chunk_text)
        else:
            bot.send_message(chat_id, chunk_text)

    while len(text) > 0:
        if len(text) <= max_len:
            _send_chunk(text)
            break

        chunk = text[:max_len]
        last_newline = chunk.rfind("\n")
        split_index = last_newline + 1 if last_newline > max_len // 2 else max_len

        _send_chunk(text[:split_index])
        text = text[split_index:]


def exercise_audio_hash(exercise_text: str) -> str:
    """Stable hash tying cached audio to one exercise text."""
    return hashlib.sha256(
        exercise_text.strip().encode("utf-8"),
    ).hexdigest()


def _sent_file_id(sent) -> str | None:
    """Telegram file_id from a send_audio/send_voice response."""
    for attr in ("audio", "voice", "document"):
        media = getattr(sent, attr, None)
        file_id = getattr(media, "file_id", None)
        if file_id:
            return str(file_id)
    return None


def send_audio_message(
    bot: TeleBot,
    chat_id: int | str,
    text: str,
    lang: str = "de",
    caption: str = "🎧 Ecco l'audio dell'esercizio!",
    filename: str = "esercizio.mp3",
) -> str | None:
    """TTS ``text`` in memory, send it, return Telegram file_id.

    The MP3 exists only as an in-memory buffer for the upload
    and is closed immediately after; nothing is written to
    disk and nothing is pre-generated. Callers store the
    returned file_id so repeats resend from Telegram's servers.
    Returns None on failure (error already reported to user).
    """
    if not text.strip():
        bot.send_message(chat_id, "⚠️ Non c'è nessun testo da convertire in audio.")
        return None

    send_chat_action(bot, chat_id, "upload_voice")
    audio_buf = None
    try:
        audio_buf = create_audio_buffer(text, lang=lang, filename=filename)
        # Telegram captions are capped at 1024 characters
        if len(caption) > 1024:
            caption = caption[:1020] + "..."
        sent = bot.send_audio(chat_id, audio_buf, caption=caption)
        return _sent_file_id(sent)
    except Exception as e:
        logger.error("Failed to generate or send audio: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione dell'audio: {e}")
        return None
    finally:
        if audio_buf is not None:
            audio_buf.close()


def handle_audio_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'audio': cached file_id resend, else translate+TTS.

    Audio is generated only on the first request for the
    current exercise (never pre-generated): Gemini translation
    + gTTS upload, then only Telegram's file_id (+ exercise
    hash + caption) is stored. Repeat requests for the same
    exercise resend by file_id -- no Gemini, no TTS, no disk.
    A new exercise clears/mismatches the cache; a failed
    resend (stale file_id) falls back to regeneration and
    overwrites the cache.
    """
    try:
        stored_exercise = storage.get_exercise(chat_id)
        payload = parse_stored_exercise(stored_exercise)
        if not payload:
            bot.send_message(chat_id, "⚠️ Nessun esercizio presente, nessun testo da elaborare.")
            return
        exercise_text = payload["italian_text"]
        ex_hash = exercise_audio_hash(exercise_text)

        cached = None
        try:
            cached = storage.get_audio_cache(chat_id)
        except Exception as e:
            logger.warning("Audio cache read failed for chat %s: %s", chat_id, e)
        if cached and cached.get("file_id") \
                and cached.get("exercise_hash") == ex_hash:
            try:
                bot.send_audio(
                    chat_id, cached["file_id"],
                    caption=cached.get("caption")
                    or "🎧 Ecco l'audio dell'esercizio!",
                )
                logger.info(
                    "Resent cached audio file_id for chat %s.", chat_id,
                )
                return
            except Exception as e:
                logger.warning(
                    "Cached audio resend failed for chat %s (%s); "
                    "regenerating.", chat_id, e,
                )
                try:
                    storage.clear_audio_cache(chat_id)
                except Exception:
                    pass

        bot.send_message(chat_id, "🎙️ Elaborazione del testo con Gemini in corso...")
        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.audio_translation(exercise_text, level=_user_level(storage, chat_id))
        translated_text = gemini.generate_content(prompt)
        if not translated_text:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta.")
            return

        bot.send_message(chat_id, "🔊 Conversione della risposta in audio in corso...")
        caption = f"🎧 **Ripasso audio da Gemini:**\n\n{translated_text}"
        if len(caption) > 1024:
            caption = caption[:1020] + "..."
        file_id = send_audio_message(
            bot=bot,
            chat_id=chat_id,
            text=translated_text,
            lang="de",
            caption=caption,
            filename="ripasso_gemini.mp3",
        )
        if file_id:
            try:
                storage.set_audio_cache(
                    chat_id, file_id, ex_hash, caption,
                )
            except Exception as e:
                logger.warning(
                    "Could not store audio cache for chat %s: %s",
                    chat_id, e,
                )
    except Exception as e:
        logger.error("Error in audio command: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione dell'audio: {e}")


# --- Always-ready next text --------------------------------------
# Same pattern as the next exercise: after a "text" reading is
# consumed, the following one is generated asynchronously and
# stored (next_text, migration 0011), so the next request is
# instant. Empty/failed slot -> synchronous generation, never
# an empty/silent reply.

_next_text_lock = threading.Lock()
_next_text_inflight: set = set()


def _generate_text(storage, gemini, chat_id) -> str:
    context_text = storage.get_context(chat_id)
    if not context_text:
        raise ValueError("learning context is empty")
    prompt = Prompts.text_msg(
        context_text, level=_user_level(storage, chat_id),
    )
    reply = gemini.generate_content(prompt)
    if not reply or not str(reply).strip():
        raise ValueError("Gemini returned no text")
    return str(reply).strip()


def _generate_and_store_next_text(bot, chat_id, storage, gemini):
    try:
        row = storage.get_next_text(chat_id)
        if row and str(row.get("status") or "").lower() == "ready" \
                and str(row.get("text") or "").strip():
            return
        storage.save_next_text(
            chat_id, _generate_text(storage, gemini, chat_id),
        )
        logger.info("Next text ready in DB for chat %s.", chat_id)
    except Exception as e:
        logger.error(
            "Next-text generation failed for chat %s: %s "
            "(retried on next trigger; consumption falls back "
            "to on-demand generation).", chat_id, e,
        )
        try:
            storage.mark_next_text_failed(chat_id, str(e))
        except Exception as mark_err:
            logger.warning(
                "Could not record next-text failure for chat "
                "%s (migration 0011 applied?): %s",
                chat_id, mark_err,
            )
    finally:
        with _next_text_lock:
            _next_text_inflight.discard(chat_id)


def ensure_next_text_async(bot, chat_id, storage, gemini) -> bool:
    """Kicks async next-text generation; True if started."""
    if getattr(storage, "supports_next_text", False) is not True:
        return False
    with _next_text_lock:
        if chat_id in _next_text_inflight:
            return False
        _next_text_inflight.add(chat_id)
    threading.Thread(
        target=_generate_and_store_next_text,
        args=(bot, chat_id, storage, gemini),
        daemon=True, name=f"next-text-{chat_id}",
    ).start()
    return True


def handle_text_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'text': ready stored text, else fallback generate.

    Consumes the always-ready next text instantly when present
    and queues the following one async; empty/failed slot (new
    user, failed async generation) generates
    synchronously -- never an empty or silent reply.
    """
    text_reply = None
    consumed = False
    if getattr(storage, "supports_next_text", False) is True:
        try:
            row = storage.get_next_text(chat_id)
        except Exception as e:
            logger.warning(
                "Could not read next text for chat %s "
                "(migration 0011 applied?); falling back: %s",
                chat_id, e,
            )
            row = None
        if row and str(row.get("status") or "").lower() == "ready" \
                and str(row.get("text") or "").strip():
            text_reply = str(row["text"]).strip()
            consumed = True
    try:
        if text_reply is None:
            send_chat_action(bot, chat_id, "typing")
            text_reply = _generate_text(storage, gemini, chat_id)
        try:
            bot.send_message(chat_id, text_reply, parse_mode="HTML")
        except Exception as e:
            logger.warning(
                "Text HTML send failed for chat %s (%s); "
                "plain-text fallback.", chat_id, e,
            )
            import re as _re
            bot.send_message(
                chat_id, _re.sub(r"</?[a-zA-Z][^>]*>", "", text_reply),
            )
    except Exception as e:
        logger.error("Error generating text: %s", e)
        bot.send_message(
            chat_id,
            "⚠️ Non sono riuscito a generare il testo. "
            "Riprova tra poco con 'text'.",
        )
        return
    if consumed:
        try:
            storage.clear_next_text(chat_id)
        except Exception as e:
            logger.warning(
                "Could not clear consumed next text for chat "
                "%s: %s", chat_id, e,
            )
    ensure_next_text_async(bot, chat_id, storage, gemini)


def handle_flashcards_command(bot: TeleBot, chat_id: int | str, storage: StorageService) -> None:
    """Handles 'flashcards': button-driven cards, one at a time.

    Deterministic random sample from the word-list context
    (no AI request), stored as a DB session; show/hide and
    navigation edit the card message in place
    (handlers/flashcards.py). No spoiler tags: Telegram
    revealed them all on the first tap.
    """
    start_flashcards(bot, chat_id, storage)

def handle_context_command(bot: TeleBot, chat_id: int | str, storage: StorageService) -> None:
    """Handles 'context': rich browser over the word lists.

    Tabs Livello/Personali, two-column table,
    pagination and regex search
    (handlers/context_browser.py) instead of dumping both
    DB blobs as one copy-paste message.
    """
    send_context(bot, storage, chat_id)


def handle_word_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'word': next pre-generated queue word.

    The shared queue holds about 100 words sampled evenly from
    every available context level, shuffled, explanations
    pre-generated in batch calls; serving one advances the
    global counter and costs no Gemini call. Repeatable. A
    failure always replies with a retry message — a manual
    command must never stay silent.
    """
    send_chat_action(bot, chat_id, "typing")
    try:
        sent = send_manual_word(
            bot=bot,
            chat_id=chat_id,
            storage=storage,
            gemini=gemini,
            level=_user_level(storage, chat_id),
        )
        if not sent:
            bot.send_message(
                chat_id,
                "⚠️ Non sono riuscito a generare una nuova parola. "
                "Riprova tra poco con 'word'.",
            )
    except Exception as e:
        logger.error("Error in word command: %s", e)
        bot.send_message(
            chat_id,
            "⚠️ Non sono riuscito a generare una nuova parola. "
            "Riprova tra poco con 'word'.",
        )


def handle_student_solution(
    bot: TeleBot,
    chat_id: int | str,
    solution_text: str,
    storage: StorageService,
    gemini: GeminiService,
    reply_to_message_id: int | None = None,
    on_correction_done=None,
) -> None:
    """Handles student exercise submissions: correction + streak.

    No PDF study guide anymore (removed 2026-12-15): after the
    correction, ``on_correction_done(chat_id)`` kicks async
    generation of the next exercise so it is ready in the DB
    for the next request. Best-effort, never blocks the reply.
    """
    try:
        stored_exercise = storage.get_exercise(chat_id)
        payload = parse_stored_exercise(stored_exercise)
        exercise_context = (
            exercise_context_text(payload)
            if payload else stored_exercise)
        logger.info("Correction request received from chat %s. Exercise length: %d", chat_id, len(exercise_context or ""))

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.exercise_correction(
            exercise_context=exercise_context,
            student_answer=solution_text,
            level=_user_level(storage, chat_id),
        )
        raw_reply = gemini.generate_content(prompt)
        # Structured reply:
        # {"items": [...], "summary": ..., "warning": 1-5}.
        # The bot renders each item deterministically: Italian
        # quote, student answer/correction table, explanation.
        # The previous {"correction": ...} shape and plain text
        # remain fallbacks when Gemini does not return the new
        # structured items (warning is then unknown for plain
        # text).
        data = parse_gemini_json(raw_reply)
        correction_payload = parse_correction_payload(data)
        correction_reply = None
        if correction_payload is not None:
            record_warning_if_needed(
                storage, chat_id, "traduzione",
                exercise_context, solution_text,
                data.get("warning"))
        elif data is not None and str(
                data.get("correction") or "").strip():
            correction_reply = str(data["correction"]).strip()
            record_warning_if_needed(
                storage, chat_id, "traduzione",
                exercise_context, solution_text,
                data.get("warning"))
        else:
            correction_reply = raw_reply
        # Claim/clear BEFORE sending the correction: a message
        # typed the moment the correction appears must not be
        # corrected against the solved exercise again. Only
        # clear if still the same exercise (Nuovo esercizio/
        # morning may have replaced it while Gemini thought).
        # A clear failure propagates to the visible error
        # reply below instead of being swallowed.
        if stored_exercise and \
                storage.get_exercise(chat_id) == stored_exercise:
            storage.clear_current_exercise(chat_id)
        if correction_payload is not None:
            send_correction(
                bot,
                chat_id,
                correction_payload,
                lambda text: send_long_message(
                    bot=bot, chat_id=chat_id, text=text,
                    parse_mode="HTML"),
            )
        else:
            send_long_message(bot=bot, chat_id=chat_id, text=correction_reply, parse_mode="HTML")

        # Update streak: the student actually did the exercise today
        from datetime import datetime
        from config import settings as cfg
        today_str = datetime.now(cfg.timezone).strftime("%Y-%m-%d")
        save_last_run_date(storage, today_str, chat_id=chat_id)
        streak, max_streak = get_streak(storage, chat_id=chat_id)
        streak_msg = format_streak_message(streak, max_streak)
        if streak_msg:
            bot.send_message(chat_id, streak_msg.strip())
        if streak in (7, 30, 100):
            react(bot, chat_id, reply_to_message_id, "🔥")
            effect_id = getattr(
                settings, "telegram_message_effect_id", "",
            )
            if effect_id:
                send_milestone(
                    bot, chat_id,
                    f"🎉 Traguardo streak: {streak} giorni!",
                    effect_id=effect_id,
                )
        update_progress_card(bot, storage, chat_id)

        # Final message carries the traduzione reply keyboard
        # as last markup: typing the answer replaced the
        # button area with the system keyboard, and only a
        # ReplyKeyboardMarkup message brings Nuovo esercizio /
        # Traduco dopo back. No inline continue button: Nuovo
        # esercizio already does that, with an exit beside it.
        bot.send_message(
            chat_id,
            "Vuoi continuare con un nuovo esercizio?",
            reply_markup=traduzione_keyboard(),
        )

        if on_correction_done is not None:
            try:
                on_correction_done(chat_id)
            except Exception as e:
                logger.warning(
                    "Next-exercise trigger failed for chat %s: %s",
                    chat_id, e,
                )

    except Exception as e:
        logger.error("Error correcting student solution: %s", e)
        err_msg = f"⚠️ Errore nell'elaborazione della richiesta: {e}"
        if reply_to_message_id:
            bot.send_message(
                chat_id, err_msg,
                reply_to_message_id=reply_to_message_id,
                reply_markup=traduzione_keyboard(),
            )
        else:
            bot.send_message(
                chat_id, err_msg,
                reply_markup=traduzione_keyboard(),
            )


def send_payment_request(
    bot: TeleBot,
    chat_id: int | str,
    access: AccessService,
    payment: PaymentService,
) -> bool:
    """Asks a free chat to subscribe, after the daily exercise.

    Returns True when a payment request was sent. Only chats on
    the ``free`` plan are asked: paying chats already subscribe,
    and blocked chats get nothing. A payment failure is logged
    and returns False instead of raising, so a broken checkout
    never breaks the morning exercise that was just sent.
    """
    try:
        if access.get_tier(chat_id) is not AccessTier.FREE:
            return False
        bot.send_message(chat_id, payment.payment_message(chat_id))
        logger.info("Payment request sent to free chat %s.", chat_id)
        return True
    except Exception as e:
        logger.warning("Failed to send payment request to chat %s: %s", chat_id, e)
        return False


def handle_test_pay_command(bot: TeleBot, chat_id: int | str, access: AccessService) -> None:
    """Handles 'test pay': a test feature reserved for paying chats."""
    tier = access.get_tier(chat_id)
    if tier is AccessTier.PAYING:
        bot.send_message(
            chat_id,
            "✅ Test pay riuscito! Il tuo piano è a pagamento: "
            "questa funzione è attiva per te.",
        )
    else:
        bot.send_message(
            chat_id,
            "💳 Questa funzione è riservata ai clienti con piano a pagamento. "
            f"Il tuo piano attuale è '{tier.value}': passa al piano a pagamento per poterla usare.",
        )


def register_handlers(bot: TeleBot, storage: StorageService, gemini: GeminiService, trigger_morning_task_fn, access: AccessService | None = None, on_correction_done=None) -> None:
    """Registers message and command routes on the TeleBot instance."""
    if access is None:
        access = DbAccessService(storage)

    # Chats already registered in this process, so the defensive
    # ensure_user on first contact costs one DB write per chat per
    # process, not one per message. /start always ensures (it is
    # idempotent and reports new vs returning).
    registered_chats: set = set()

    def ensure_registered(message, chat_id, from_user=None) -> bool:
        """Registers chat_id as free if new; True when just created.

        A storage failure is logged and never blocks the reply.
        """
        ensure = getattr(storage, "ensure_user", None)
        if ensure is None:
            return False
        if from_user is None:
            from_user = getattr(message, "from_user", None)
        try:
            created = bool(ensure(
                chat_id,
                username=getattr(from_user, "username", None),
                first_name=getattr(from_user, "first_name", None),
            ))
        except Exception:
            logger.exception(
                "Could not register chat %s in storage.", chat_id
            )
            return False
        registered_chats.add(chat_id)
        return created

    REGISTRATION_CLOSED_MESSAGE = (
        "Le registrazioni al servizio sono chiuse momentaneamente")

    def registration_blocked(chat_id) -> bool:
        """New chat while admin guard is off; existing unaffected."""
        if chat_id in registered_chats:
            return False
        try:
            if getattr(storage, "is_user_registered", lambda c: True)(chat_id):
                registered_chats.add(chat_id)
                return False
            return not getattr(storage, "is_registration_open", lambda: True)()
        except Exception:
            logger.exception(
                "Registration guard check failed for chat %s; "
                "allowing request.", chat_id)
            return False

    def blocked_callback(call, chat_id) -> bool:
        if not registration_blocked(chat_id):
            return False
        bot.answer_callback_query(call.id)
        bot.send_message(chat_id, REGISTRATION_CLOSED_MESSAGE)
        return True

    @bot.message_handler(func=lambda msg: bool(msg.text and msg.text.strip()))
    def on_text_message(message: Message):
        text = message.text.strip()
        command = text.lower()
        # First token, without @botname suffix: "/start", "/start payload"
        command_token = command.split()[0].split("@")[0] if command else ""
        chat_id = message.chat.id
        # Deep-link claim tokens are secrets-in-waiting: never log
        # the payload of a /start claim_... link.
        log_text = text
        payload = parse_start_payload(text)
        if payload is not None and payload.kind == "claim":
            log_text = "/start claim_<redacted>"
        logger.info("Message received from %s: '%s'", chat_id, log_text)

        # Temporary admin-only /logs (services/admin_logs.py).
        # Normally consumed by the webhook fast path in bot.py
        # before the handler pool; this is the fallback for any
        # other delivery path. Never listed in public help.
        # DB role value must reach admin (9999); denial silent.
        if parse_logs_command(text) is not None:
            handle_logs_command(
                bot,
                chat_id,
                text,
                rate_limiter=DEFAULT_RATE_LIMITER,
                service_name=getattr(
                    settings, "log_service_name", "geminibot"
                ),
                known_secrets=(
                    settings.telegram_token,
                    settings.telegram_webhook_secret,
                    *settings.gen_api_keys,
                    settings.oracle_db_password,
                    settings.oracle_wallet_password,
                    settings.stripe_api_key,
                ),
                role_value_provider=getattr(
                    storage, "get_user_role_value", lambda chat_id: 0
                ),
            )
            return

        # Admin-only /warnings export (services/warnings.py),
        # like /logs: any mode, non-admins silent, never listed
        # in public help (admin command-menu scope only).
        if is_warnings_command(text):
            handle_warnings_command(bot, chat_id, text, storage)
            return

        # Admin-only registration guard. Slash and plain forms,
        # @botname suffix accepted. Non-admins: silent (new chats
        # get the closed warning below when guard is off).
        if command_token in ("/registeroff", "/registeron") or \
                command in ("registeroff", "registeron"):
            try:
                admin = storage.is_admin(chat_id)
            except Exception:
                logger.exception(
                    "Admin check failed for chat %s; denying.", chat_id)
                admin = False
            if admin:
                open_ = command_token == "/registeron" or \
                    command == "registeron"
                try:
                    previous = storage.set_registration_open(open_)
                except Exception:
                    logger.exception(
                        "Could not set registration guard.")
                    bot.send_message(
                        chat_id,
                        "⚠️ Non sono riuscito a modificare lo stato "
                        "delle registrazioni.")
                    return
                if open_ and previous:
                    text_reply = "🔓 Le registrazioni sono già aperte."
                elif open_:
                    text_reply = "🔓 Registrazioni riaperte."
                elif not previous:
                    text_reply = "🔒 Le registrazioni sono già chiuse."
                else:
                    text_reply = (
                        "🔒 Registrazioni chiuse. I nuovi utenti "
                        "non potranno registrarsi; quelli esistenti "
                        "non sono interessati.")
                bot.send_message(chat_id, text_reply)
                return
            if registration_blocked(chat_id):
                bot.send_message(
                    chat_id, REGISTRATION_CLOSED_MESSAGE)
            return

        if registration_blocked(chat_id):
            bot.send_message(chat_id, REGISTRATION_CLOSED_MESSAGE)
            return

        # Access guard: blocked chats get no feature (and are not
        # registered/refreshed); free and paying continue below.
        tier = access.get_tier(chat_id)
        if tier is AccessTier.BLOCKED:
            logger.warning("Blocked message from chat_id %s. Ignoring.", chat_id)
            bot.reply_to(message, "⛔ Non sei autorizzato ad usare questo bot.")
            return

        # /start: register a new chat_id as free (idempotent for
        # existing users), leave any mode in progress (idle:
        # 8 pinned home buttons), and welcome.
        if command_token == "/start":
            created = ensure_registered(message, chat_id)
            # /start escapes any personal-words wizard in progress.
            clear_personal_word_wizard(storage, chat_id)
            _set_mode(storage, chat_id, "")
            # Card first (silent edit+re-pin): welcome and its
            # home-buttons follow-up stay the last markup.
            update_progress_card(bot, storage, chat_id)
            send_welcome(
                bot, storage, chat_id, created, message=message,
            )
            # Admins get the /logs command-menu scope for this
            # chat (display only; role is re-checked per call).
            try:
                if storage.is_admin(chat_id):
                    threading.Thread(
                        target=setup_admin_commands,
                        args=(bot, chat_id), daemon=True,
                    ).start()
            except Exception as e:
                logger.warning(
                    "Admin menu-scope check failed for %s: %s",
                    chat_id, e,
                )
            # Deep-link payload (?start=website / lezioni_... / ref_... /
            # claim_...): route after the welcome so registration
            # and the idle home buttons always happen first.
            payload = parse_start_payload(text)
            if payload is not None:
                if payload.kind == "website":
                    # Landing-page CTA: welcome already sent,
                    # go straight to the first exercise.
                    send_chat_action(bot, chat_id, "typing")
                    enter_traduzione(
                        bot, storage, chat_id,
                        "🎉 Benvenuto dal sito! Ecco il tuo "
                        "primo esercizio:",
                    )
                    threading.Thread(
                        target=trigger_morning_task_fn,
                        args=(chat_id, False), daemon=True,
                    ).start()
                elif payload.kind == "lezioni":
                    enter_lezioni(bot, storage, chat_id)
                elif payload.kind == "ref":
                    bot.send_message(
                        chat_id,
                        "🤝 Grazie per l'invito! Tocca 📚 Lezioni "
                        "per iniziare, o ✏️ Esercizio per il "
                        "primo esercizio.",
                        reply_markup=keyboard_for(storage, chat_id),
                    )
                elif payload.kind == "claim":
                    # Recognised, never redeemed from a link
                    # parameter alone: granting a paid tier needs
                    # the payment-claim flow, not a guessable URL.
                    bot.send_message(
                        chat_id,
                        "🔗 Ho ricevuto il tuo link di attivazione. "
                        "L'attivazione automatica non è ancora "
                        "disponibile: il tuo piano resta quello "
                        "attuale. Se hai pagato sul sito, "
                        "contattaci per completare l'attivazione.",
                        reply_markup=keyboard_for(storage, chat_id),
                    )
                elif payload.kind == "invalid":
                    bot.send_message(
                        chat_id,
                        "⚠️ Il link che hai usato non è valido, "
                        "ma sei comunque registrato: usa i "
                        "pulsanti qui sotto.",
                        reply_markup=keyboard_for(storage, chat_id),
                    )
                else:
                    bot.send_message(
                        chat_id,
                        "👋 Benvenuto! Usa i pulsanti qui sotto "
                        "per iniziare.",
                        reply_markup=keyboard_for(storage, chat_id),
                    )
            return

        # Defensive auto-registration: a chat whose first message
        # is not /start is still added as free (once per process).
        if chat_id not in registered_chats:
            ensure_registered(message, chat_id)

        # Conversation mode takes precedence over the normal
        # commands: "conversation" (re)starts it, "stop" ends it,
        # and any other message — including words that are commands
        # outside the mode, like "traduzione" — is a reply in the
        # conversation. The morning exercise does not end the
        # mode either: it arrives with a Comincia traduzione
        # inline button (ux:traduzione callback). Reply-keyboard
        # labels follow the
        # same rule: inside a conversation only Stop/Hint are
        # commands, other labels are conversation replies.
        mode = _mode(storage, chat_id)
        in_conversation = mode == CONVERSATION_STATUS

        # /livello and /progress are explicit settings/status
        # commands: they escape conversation mode instead of
        # being swallowed as conversation replies (which made
        # /livello appear to display nothing). /lezioni and
        # /parola escape the same way. Other plain words keep
        # conversation precedence, like "traduzione" and "word".
        # The only lessons command is /lezioni (plain "lezioni"
        # too): /lesson and /lezione fall through as ordinary
        # text, like any other non-command.
        settings_command = command_token in (
            "/livello", "/progress", "/progresso",
            "/lezioni", "/parola", "/context",
        ) or command in (
            "livello", "progress", "progresso",
            "lezioni", "parola", "context",
        )

        # Personal-words wizard (/parola): typed input belongs
        # to the wizard while one is active, ahead of
        # conversation replies and lesson answers. Settings/
        # status commands (and /help, "?") escape it and clear
        # its state; "annulla" is handled inside the wizard.
        # No active wizard (or migration 0018 not applied yet)
        # falls through to the normal handling below.
        # Mode exit buttons win over wizard/search typed input:
        # the button is visible during those flows, tapping it
        # must exit, not be swallowed as a word/search query.
        if (text == "Traduco dopo" and mode == TRADUZIONE_STATUS) or (
                text == "Chiudi lezioni" and mode == LEZIONI_STATUS):
            clear_personal_word_wizard(storage, chat_id)
            exit_to_idle(
                bot, storage, chat_id,
                "👌 Va bene, traduci dopo."
                if mode == TRADUZIONE_STATUS else
                "👋 Lezioni chiuse.",
            )
            return
        # Explicit commands and reply-keyboard labels escape
        # wizard/search overlays. Before this, tapping e.g.
        # Traduzione while a wizard was active fed the label
        # to the wizard as a German word. Plain command words
        # inside conversation stay conversation replies
        # (settings/slash commands still escape).
        label_command = canonical_input(
            text, in_conversation=in_conversation)
        plain_commands = (
            "traduzione", "ancora", "conversation", "lezioni",
            "parola", "context", "livello", "progress",
            "progresso", "word", "audio", "streak", "text",
            "flashcards", "flashcard", "demoquiz", "stop",
            "help", "test pay",
        )
        explicit_input = bool(
            settings_command or label_command is not None
            or text == "?"
            or command_token.startswith("/")
            or (not in_conversation and command in plain_commands)
        )
        if explicit_input:
            clear_personal_word_wizard(storage, chat_id)
        elif handle_context_search_text(bot, storage, chat_id, text):
            return
        elif handle_personal_word_text(bot, storage, chat_id, text):
            return
        if in_conversation and not settings_command \
                and not command_token.startswith("/"):
            # Slash commands escape conversation; plain words
            # (incl. "traduzione") stay conversation replies.
            label_command = canonical_input(text, in_conversation=True)
            if label_command == "hint":
                handle_conversation_hint(bot, chat_id, storage)
                return
            if label_command == "stop" or command in ("stop", "/stop"):
                stop_conversation(bot, chat_id, storage)
                return
            if command not in ("conversation", "/conversation"):
                threading.Thread(
                    target=handle_conversation_reply,
                    args=(bot, chat_id, text, storage, gemini),
                    daemon=True,
                ).start()
                return
            # "conversation" inside the mode restarts it (below).

        # Reply-keyboard labels (mode exit buttons + legacy
        # home labels) map to canonical commands.
        label_command = canonical_input(text)
        if label_command is not None:
            command = label_command

        # Mode exit buttons: empty status, 8 home buttons restored.
        if command == "traduzione_new":
            # Discard current unsolved exercise, serve next
            # ready one (trigger replenishes the following).
            try:
                storage.clear_current_exercise(chat_id)
            except Exception as e:
                # force_new below overwrites current anyway;
                # log loudly, never silently.
                logger.error(
                    "Could not discard exercise for chat %s: %s",
                    chat_id, e,
                )
            send_chat_action(bot, chat_id, "typing")
            start_traduzione(
                bot, storage, chat_id, trigger_morning_task_fn,
                force_new=True,
            )
            return
        if command == "traduzione_exit":
            exit_to_idle(
                bot, storage, chat_id,
                "👌 Va bene, traduci dopo. L'esercizio resta "
                "qui sopra quando vuoi riprenderlo.",
            )
            return
        if command == "lezioni_exit":
            exit_to_idle(
                bot, storage, chat_id,
                "👋 Lezioni chiuse.",
            )
            return

        if command in ("conversation", "/conversation"):
            # Status synchronously, before the async start:
            # a fast reply must already route as conversation.
            _set_mode(storage, chat_id, CONVERSATION_STATUS)
            send_chat_action(bot, chat_id, "typing")
            threading.Thread(
                target=start_conversation,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command in ("stop", "/stop"):
            # Stop exits whichever mode is active.
            if mode == TRADUZIONE_STATUS:
                exit_to_idle(
                    bot, storage, chat_id,
                    "👌 Va bene, traduci dopo.",
                )
            elif mode == LEZIONI_STATUS:
                exit_to_idle(
                    bot, storage, chat_id,
                    "👋 Lezioni chiuse.",
                )
            else:
                stop_conversation(bot, chat_id, storage)
            return

        # Hidden static demo quiz (handlers/demo_quiz.py): not in
        # the public help. Checked after conversation precedence,
        # so inside conversation mode it is a reply like "word".
        if command in ("demoquiz", "/demoquiz") or command_token == "/demoquiz":
            start_demo_quiz(bot, chat_id)
            return

        if text == "?" or command in ("/help", "help"):
            bot.reply_to(
                message, format_supported_inputs(),
                reply_markup=keyboard_for(storage, chat_id),
            )
            return

        if command == "lezioni" or command_token == "/lezioni":
            enter_lezioni(bot, storage, chat_id)
            return

        if command == "parola" or command_token == "/parola":
            start_personal_words(bot, storage, chat_id)
            return

        # command_token strips any @botname suffix, so
        # "/livello@BotName" from the command menu matches too.
        if command in ("progress", "progresso") or command_token in (
            "/progress", "/progresso",
        ):
            # Fresh status message every time; never pin or
            # edit the pinned card from this command.
            send_progress_status(bot, storage, chat_id)
            return

        if command == "livello" or command_token == "/livello":
            send_level_picker(bot, storage, chat_id)
            return

        if command in ("traduzione", "/traduzione", "ancora", "/ancora"):  # ancora: legacy alias, not advertised
            send_chat_action(bot, chat_id, "typing")
            start_traduzione(
                bot, storage, chat_id, trigger_morning_task_fn,
            )
            return

        # "word" is checked after conversation precedence above:
        # inside conversation mode it is a conversation reply,
        # like every other command word.
        if command in ("word", "/word") or command_token == "/word":
            bot.reply_to(message, "✨ Cerco una parola nuova per te...")
            threading.Thread(
                target=handle_word_command,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command in ("audio", "/audio"):
            bot.reply_to(message, "🎙️ Richiesta audio ricevuta. Elaborazione in corso...")
            threading.Thread(
                target=handle_audio_command,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command == "context" or command_token == "/context":
            handle_context_command(bot, chat_id, storage)
            return

        if command in ("streak", "/streak"):
            streak, max_streak = get_streak(storage, chat_id=chat_id)
            update_progress_card(bot, storage, chat_id)
            if streak == 0:
                text_out = "📊 Non hai ancora iniziato nessuna streak. Scrivi 'traduzione' per fare un esercizio!"
            else:
                text_out = format_streak_message(streak, max_streak).strip()
            bot.send_message(
                chat_id, text_out,
                reply_markup=keyboard_for(storage, chat_id),
            )
            return

        if command in ("text", "/text"):
            bot.reply_to(message, "Preparazione del testo dal contesto...")
            threading.Thread(
                target=handle_text_command,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command in ("flashcards", "flashcard", "/flashcards", "/flashcard"):
            # Instant deterministic sampling: no thread, no AI.
            handle_flashcards_command(bot, chat_id, storage)
            return

        if command == "test pay":
            handle_test_pay_command(bot, chat_id, access)
            return

        # Final free-text dispatch is by stored status ONLY.
        # A lesson attempt session must never intercept text
        # outside lezioni mode (stale session + traduzione
        # status gave lesson feedback to a translation), and
        # lezioni text must never fall through to traduzione
        # correction.
        if mode == LEZIONI_STATUS:
            if handle_lesson_text_answer(bot, storage, chat_id, text):
                return
            bot.send_message(
                chat_id,
                "📚 Scegli un capitolo qui sopra, oppure tocca "
                "Chiudi lezioni per uscire.",
                reply_markup=lezioni_keyboard(),
            )
            return

        if mode == "":
            # Idle: discard, invite practice, 8 home buttons.
            # Abandon any diverged lesson session so it can
            # never intercept a later message.
            try:
                storage.abandon_lesson_sessions(chat_id)
            except Exception:
                pass
            bot.send_message(
                chat_id,
                "Facciamo un po' di pratica? "
                "Scegli un pulsante qui sotto 👇",
                reply_markup=home_keyboard(
                    _user_level(storage, chat_id)),
            )
            return

        if mode == TRADUZIONE_STATUS:
            try:
                current_exercise = storage.get_exercise(chat_id)
            except Exception:
                current_exercise = ""
            if not (isinstance(current_exercise, str)
                    and current_exercise.strip()):
                # No unsolved exercise: typed text is not a
                # solution to anything; serve the next one.
                send_chat_action(bot, chat_id, "typing")
                start_traduzione(
                    bot, storage, chat_id, trigger_morning_task_fn,
                )
                return
            threading.Thread(
                target=handle_student_solution,
                args=(bot, chat_id, text, storage, gemini, message.message_id, on_correction_done),
                daemon=True,
            ).start()
            return

        # Conversation replies were handled above; reaching
        # here means a status we do not recognise as free
        # text. Never guess traduzione.
        bot.send_message(
            chat_id,
            "Facciamo un po' di pratica? "
            "Scegli un pulsante qui sotto 👇",
            reply_markup=keyboard_for(storage, chat_id),
        )

    # Inline-keyboard button taps (demo quiz). Telegram delivers
    # these as callback_query updates, which the webhook
    # registration must list in allowed_updates.
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "") and call.data.startswith("dq:")
        )
    )
    def on_demo_quiz_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            logger.warning(
                "Blocked callback from chat_id %s. Ignoring.", chat_id
            )
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        handle_demo_callback(bot, call)

    # Flashcard buttons (fc: prefix): show/hide one solution
    # at a time, prev/next, restart, new set. Same
    # callback_query delivery; no re-registration needed.
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "")
            and call.data.startswith(FLASHCARD_CALLBACK_PREFIX)
        )
    )
    def on_flashcard_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            logger.warning(
                "Blocked flashcard callback from chat_id %s. "
                "Ignoring.", chat_id,
            )
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        handle_flashcard_callback(bot, call, storage)

    # Lesson chapter/exercise buttons (lesson: prefix).
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "")
            and call.data.startswith(LESSON_CALLBACK_PREFIX)
        )
    )
    def on_lesson_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            logger.warning(
                "Blocked lesson callback from chat_id %s. Ignoring.",
                chat_id,
            )
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        if chat_id not in registered_chats:
            ensure_registered(
                call.message, chat_id,
                from_user=getattr(call, "from_user", None),
            )
        if _mode(storage, chat_id) != LEZIONI_STATUS:
            # Navigation taps (list/chapter/start/redo) enter
            # lezioni. Answer taps only re-enter when their
            # session is still active; a stale answer button
            # must not drag the user into lezioni mode just to
            # show a stale toast.
            parts = call.data[len(LESSON_CALLBACK_PREFIX):].split(":")
            action = parts[0] if parts else ""
            enter = action in ("list", "ch", "start", "redo")
            if not enter and action in ("ans", "tok", "ord", "next") \
                    and len(parts) >= 2:
                try:
                    session = storage.get_lesson_session(
                        chat_id, int(parts[1]))
                    enter = bool(
                        session and session.get("state") == "active")
                except Exception:
                    enter = False
            if enter:
                _set_mode(storage, chat_id, LEZIONI_STATUS)
                bot.send_message(
                    chat_id,
                    "📚 Modalità lezioni. Tocca Chiudi lezioni "
                    "quando vuoi uscire.",
                    reply_markup=lezioni_keyboard(),
                )
        handle_lesson_callback(bot, call, storage)

    # Personal-words wizard buttons (pw: prefix). Same
    # callback_query delivery; state is DB-backed (0018), so a
    # tap landing on the other instance continues the wizard.
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "")
            and call.data.startswith(PERSONAL_WORD_CALLBACK_PREFIX)
        )
    )
    def on_personal_word_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            logger.warning(
                "Blocked personal-word callback from chat_id %s. "
                "Ignoring.", chat_id,
            )
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        # Only the chat owner may edit its personal words: in a
        # private chat the tapping user id equals chat_id.
        from_id = getattr(
            getattr(call, "from_user", None), "id", None,
        )
        if isinstance(from_id, int) and from_id != chat_id:
            logger.warning(
                "Ignoring personal-word callback for chat %s "
                "from user %s.", chat_id, from_id,
            )
            bot.answer_callback_query(call.id)
            return
        if chat_id not in registered_chats:
            ensure_registered(
                call.message, chat_id,
                from_user=getattr(call, "from_user", None),
            )
        handle_personal_word_callback(bot, call, storage)

    # Context browser buttons (ctx: prefix): tabs, pagination,
    # search. Tab/page in callback data, search state in DB.
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "")
            and call.data.startswith(CONTEXT_CALLBACK_PREFIX)
        )
    )
    def on_context_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        if chat_id not in registered_chats:
            ensure_registered(
                call.message, chat_id,
                from_user=getattr(call, "from_user", None),
            )
        handle_context_callback(bot, call, storage)

    # Progress-card inline buttons (ux: prefix).
    # Same callback_query delivery as the demo quiz; no new
    # webhook update kind, so no re-registration is needed.
    @bot.callback_query_handler(
        func=lambda call: bool(
            getattr(call, "data", "")
            and call.data.startswith(PROGRESS_CALLBACK_PREFIX)
        )
    )
    def on_ux_callback(call):
        chat_id = call.message.chat.id
        if access.get_tier(chat_id) is AccessTier.BLOCKED:
            logger.warning(
                "Blocked UX callback from chat_id %s. Ignoring.",
                chat_id,
            )
            bot.answer_callback_query(call.id)
            return
        if blocked_callback(call, chat_id):
            return
        action = call.data[len(PROGRESS_CALLBACK_PREFIX):]
        bot.answer_callback_query(call.id)
        if chat_id not in registered_chats:
            # call.message was sent by the bot; the tapping user
            # is call.from_user.
            ensure_registered(
                call.message, chat_id,
                from_user=getattr(call, "from_user", None),
            )
        if action in ("traduzione", "ancora"):  # ancora: legacy callback from old buttons
            send_chat_action(bot, chat_id, "typing")
            start_traduzione(
                bot, storage, chat_id, trigger_morning_task_fn,
            )
        elif action == "livello":
            send_level_picker(bot, storage, chat_id)
        elif action.startswith("livello:"):
            # Only the chat owner may change its level: in a
            # private chat the tapping user id equals chat_id.
            from_id = getattr(
                getattr(call, "from_user", None), "id", None,
            )
            if from_id is not None and from_id != chat_id:
                logger.warning(
                    "Ignoring level change for chat %s from "
                    "user %s.", chat_id, from_id,
                )
                return
            handle_level_change(
                bot, storage, chat_id,
                action[len("livello:"):],
                message_id=getattr(call.message, "message_id", None),
            )
        elif action == "lezioni":
            enter_lezioni(bot, storage, chat_id)
        elif action == "context":
            send_context(bot, storage, chat_id)
        elif action == "conversation":
            _set_mode(storage, chat_id, CONVERSATION_STATUS)
            send_chat_action(bot, chat_id, "typing")
            threading.Thread(
                target=start_conversation,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
        else:
            logger.warning("Ignoring unknown UX callback %r", call.data)
