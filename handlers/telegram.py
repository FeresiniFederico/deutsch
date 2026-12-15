"""
Telegram message and command handlers.
"""
import logging
import threading
from telebot import TeleBot
from telebot.types import Message
from config import settings
from prompts.templates import Prompts
from services.storage import CONVERSATION_STATUS, StorageService
from handlers.conversation import (
    handle_conversation_hint,
    handle_conversation_reply,
    start_conversation,
    stop_conversation,
)
from services.telegram_ux import (
    PROGRESS_CALLBACK_PREFIX,
    canonical_input,
    home_keyboard,
    parse_start_payload,
    react,
    send_chat_action,
    send_lesson_card,
    send_milestone,
    setup_admin_commands,
    update_progress_card,
)
from services.access import AccessService, AccessTier, DefaultAccessService
from services.payment import PaymentService
from services.gemini import GeminiService
from services.tts import create_audio_buffer
from state import get_streak, format_streak_message, save_last_run_date
from services.pdf_guide import html_to_pdf_buffer
from services.admin_logs import (
    DEFAULT_RATE_LIMITER,
    handle_logs_command,
    parse_logs_command,
)
from services.word_of_day import send_manual_word
from services.spoilers import apply_flashcard_spoilers
from handlers.demo_quiz import handle_demo_callback, start_demo_quiz

logger = logging.getLogger(__name__)


def _user_level(storage: StorageService, chat_id) -> str | None:
    """User's CEFR level for prompt framing (None = prompt fallback).

    Oracle reads users.level_code; Sheets returns DEFAULT_LEVEL
    (default A1).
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

# Inputs recognised by on_text_message, as (input, description) pairs.
# The "?" help reply is built from this list, so keep it in sync with
# the dispatch branches in register_handlers below.
SUPPORTED_INPUTS = (
    ("/start", "Registrati (piano gratuito) e mostra il benvenuto"),
    ("?", "Mostra questo elenco dei comandi disponibili"),
    ("ancora", "Avvia manualmente un nuovo esercizio (task mattutino)"),
    ("lezione", "Lezione di grammatica con quiz deterministico"),
    ("progress", "Mostra e aggiorna la scheda progressi fissata"),
    ("word", "Una parola tedesca a caso per il tuo livello, con etimologia ed esempi"),
    ("audio", "Genera l'audio dell'esercizio del giorno"),
    ("context", "Mostra il contesto attuale di apprendimento"),
    ("streak", "Mostra la tua streak di giorni consecutivi"),
    ("text", "Genera un testo di lettura dal contesto attuale"),
    ("flashcards", "Genera flashcards interattive dal contesto attuale"),
    ("test pay", "Funzione di prova riservata ai clienti con piano a pagamento"),
    ("conversation", "Avvia una conversazione in tedesco con una persona finta (audio + testo nascosto)"),
    ("stop", "Termina la conversazione in corso"),
)


def format_supported_inputs() -> str:
    """Builds the help message listing every input the bot supports."""
    lines = ["❓ Comandi disponibili:", ""]
    for cmd, description in SUPPORTED_INPUTS:
        lines.append(f"• {cmd} — {description}")
    lines.append("")
    lines.append(
        "✍️ Qualsiasi altro testo viene trattato come la soluzione "
        "all'esercizio del giorno e viene corretto. In modalità "
        "conversazione, invece, ogni messaggio è una risposta nella "
        "conversazione (scrivi 'stop' per uscire)."
    )
    return "\n".join(lines)


def format_welcome(created: bool) -> str:
    """Welcome message for /start (new vs returning user)."""
    greeting = (
        "👋 Benvenuto! Ti ho registrato con il piano gratuito."
        if created else
        "👋 Bentornato! Il tuo account è già attivo."
    )
    return (
        f"{greeting}\n\n"
        "🇩🇪 Sono il tuo bot per imparare il tedesco: ogni mattina "
        "ricevi un esercizio, puoi rispondere e ti correggo, e "
        "puoi fare conversazione con una persona finta.\n\n"
        + format_supported_inputs()
    )


def handle_help_command(bot: TeleBot, chat_id: int | str) -> None:
    """Handles '?' request: sends the list of supported inputs."""
    bot.send_message(
        chat_id, format_supported_inputs(),
        reply_markup=home_keyboard(),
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


def send_audio_message(
    bot: TeleBot,
    chat_id: int | str,
    text: str,
    lang: str = "de",
    caption: str = "🎧 Ecco l'audio dell'esercizio!",
    filename: str = "esercizio.mp3",
) -> None:
    """Converts text to MP3 audio and sends it to the specified chat."""
    if not text.strip():
        bot.send_message(chat_id, "⚠️ Non c'è nessun testo da convertire in audio.")
        return

    send_chat_action(bot, chat_id, "upload_voice")
    try:
        audio_buf = create_audio_buffer(text, lang=lang, filename=filename)
        # Telegram captions are capped at 1024 characters
        if len(caption) > 1024:
            caption = caption[:1020] + "..."
        bot.send_audio(chat_id, audio_buf, caption=caption)
    except Exception as e:
        logger.error("Failed to generate or send audio: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione dell'audio: {e}")


def handle_audio_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'audio': translates the current exercise to German, then TTS."""
    try:
        bot.send_message(chat_id, "🎙️ Elaborazione del testo con Gemini in corso...")
        exercise_text = storage.get_exercise(chat_id)

        if not exercise_text:
            bot.send_message(chat_id, "⚠️ Nessun esercizio presente, nessun testo da elaborare.")
            return

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.audio_translation(exercise_text, level=_user_level(storage, chat_id))
        translated_text = gemini.generate_content(prompt)

        if not translated_text:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta.")
            return

        bot.send_message(chat_id, "🔊 Conversione della risposta in audio in corso...")
        caption = f"🎧 **Ripasso audio da Gemini:**\n\n{translated_text}"
        send_audio_message(
            bot=bot,
            chat_id=chat_id,
            text=translated_text,
            lang="de",
            caption=caption,
            filename="ripasso_gemini.mp3",
        )
    except Exception as e:
        logger.error("Error in audio command: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione dell'audio: {e}")


def handle_text_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'text' request: generates text."""
    try:
        bot.send_message(chat_id, "Generazione del testo in corso...")
        context_text = storage.get_context(chat_id)

        if not context_text:
            bot.send_message(chat_id, "⚠️ Il contesto è vuoto, impossibile generare il testo.")
            return

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.text_msg(context_text, level=_user_level(storage, chat_id))
        text_reply = gemini.generate_content(prompt)

        if not text_reply:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta per il testo.")
            return

        bot.send_message(chat_id, text_reply, parse_mode="HTML")
    except Exception as e:
        logger.error("Error generating text: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione del testo: {e}")


def handle_flashcards_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'flashcards': HTML spoiler flashcards from the context."""
    try:
        bot.send_message(chat_id, "🃏 Generazione delle Flashcards interattive in corso...")
        context_text = storage.get_context(chat_id)

        if not context_text:
            bot.send_message(chat_id, "⚠️ Il contesto è vuoto, impossibile generare le flashcards.")
            return

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.flashcards(context_text, level=_user_level(storage, chat_id))
        flashcards_reply = gemini.generate_content(prompt)

        if not flashcards_reply:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta per le flashcards.")
            return

        # One spoiler per card: split any grouped spoiler block
        # the model emits so each card reveals independently,
        # and escape the rest for HTML parse mode.
        final_msg = (
            f"🃏 <b>Le tue Flashcards Interattive:</b>\n"
            f"<i>(Clicca su ogni testo nascosto per svelare solo "
            f"quella traduzione)</i>\n\n"
            f"{apply_flashcard_spoilers(str(flashcards_reply))}"
        )
        bot.send_message(chat_id, final_msg, parse_mode="HTML")
    except Exception as e:
        logger.error("Error generating flashcards: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione delle flashcards: {e}")


def handle_context_command(bot: TeleBot, chat_id: int | str, storage: StorageService) -> None:
    """Handles 'context': shows the current learning context."""
    try:
        context_text = storage.get_context(chat_id)
        if not context_text:
            bot.send_message(chat_id, "⚠️ Il contesto è attualmente vuoto.")
        else:
            send_long_message(chat_id=chat_id, bot=bot, text=f"📚 **Contesto attuale:**\n\n{context_text}")
    except Exception as e:
        logger.error("Error fetching context: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore nel recupero del contesto: {e}")


def handle_word_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'word': one random German word for the DB level.

    Any word is fine, in the learning context or not. The
    explanation carries translation, etymology, derivations
    and examples. Repeatable. A failure always replies with a
    retry message — a manual command must never stay silent.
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
) -> None:
    """Handles student exercise submissions: correction + streak + PDF."""
    try:
        exercise_context = storage.get_exercise(chat_id)
        logger.info("Correction request received from chat %s. Exercise length: %d", chat_id, len(exercise_context))

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.exercise_correction(
            exercise_context=exercise_context,
            student_answer=solution_text,
            level=_user_level(storage, chat_id),
        )
        correction_reply = gemini.generate_content(prompt)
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

        # Step 2: scheda approfondita in HTML -> PDF -> Telegram
        try:
            bot.send_message(chat_id, "📘 Sto preparando il PDF di approfondimento sugli errori e sulla grammatica...")
            send_chat_action(bot, chat_id, "upload_document")
            html_prompt = Prompts.correction_study_guide_html(
                exercise_context=exercise_context,
                student_answer=solution_text,
                correction_reply=correction_reply,
                level=_user_level(storage, chat_id),
            )
            html_guide = gemini.generate_content(html_prompt)

            if not html_guide.strip():
                logger.warning("Empty HTML study guide returned by Gemini.")
                bot.send_message(chat_id, "⚠️ Impossibile generare il PDF di approfondimento: risposta vuota.")
                return

            pdf_buf = html_to_pdf_buffer(html_guide)
            bot.send_document(
                chat_id,
                pdf_buf,
                caption="📘 Approfondimento errori e argomenti grammaticali (PDF)",
                reply_to_message_id=reply_to_message_id,
            )
        except Exception as pdf_err:
            logger.error("Failed to generate or send study guide PDF: %s", pdf_err)
            bot.send_message(
                chat_id,
                f"⚠️ La correzione è andata a buon fine, ma c'è stato un errore nel PDF: {pdf_err}",
            )

    except Exception as e:
        logger.error("Error correcting student solution: %s", e)
        err_msg = f"⚠️ Errore nell'elaborazione della richiesta: {e}"
        if reply_to_message_id:
            bot.send_message(chat_id, err_msg, reply_to_message_id=reply_to_message_id)
        else:
            bot.send_message(chat_id, err_msg)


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


def register_handlers(bot: TeleBot, storage: StorageService, gemini: GeminiService, trigger_morning_task_fn, access: AccessService | None = None) -> None:
    """Registers message and command routes on the TeleBot instance."""
    if access is None:
        access = DefaultAccessService()

    # Chats already registered in this process, so the defensive
    # ensure_user on first contact costs one DB write per chat per
    # process, not one per message. /start always ensures (it is
    # idempotent and reports new vs returning).
    registered_chats: set = set()

    def ensure_registered(message, chat_id, from_user=None) -> bool:
        """Registers chat_id as free if new; True when just created.

        Sheets backend: no-op returning False. A storage failure
        is logged and never blocks the reply.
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
                    settings.gen_api_key,
                    settings.oracle_db_password,
                    settings.oracle_wallet_password,
                    settings.stripe_api_key,
                ),
                role_value_provider=getattr(
                    storage, "get_user_role_value", lambda chat_id: 0
                ),
            )
            return

        # Access guard: blocked chats get no feature (and are not
        # registered/refreshed); free and paying continue below.
        tier = access.get_tier(chat_id)
        if tier is AccessTier.BLOCKED:
            logger.warning("Blocked message from chat_id %s. Ignoring.", chat_id)
            bot.reply_to(message, "⛔ Non sei autorizzato ad usare questo bot.")
            return

        # /start: register a new chat_id as free (idempotent for
        # existing users: tier/status preserved), leave any
        # conversation in progress, and welcome with the commands.
        if command_token == "/start":
            created = ensure_registered(message, chat_id)
            try:
                if storage.get_conversation_status(chat_id) == CONVERSATION_STATUS:
                    storage.set_conversation_status(chat_id, "")
                    storage.set_conversation_history(chat_id, [])
            except Exception as e:
                logger.warning(
                    "Could not reset conversation on /start for %s: %s",
                    chat_id, e,
                )
            bot.reply_to(
                message, format_welcome(created),
                reply_markup=home_keyboard(),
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
            update_progress_card(bot, storage, chat_id)
            # Deep-link payload (?start=lesson_... / ref_... /
            # claim_...): route after the welcome so registration
            # and the home keyboard always happen first.
            payload = parse_start_payload(text)
            if payload is not None:
                if payload.kind == "lesson":
                    send_lesson_card(bot, chat_id)
                elif payload.kind == "ref":
                    bot.send_message(
                        chat_id,
                        "🤝 Grazie per l'invito! Tocca 📚 Lezione "
                        "per iniziare, o ✏️ Esercizio per il "
                        "primo esercizio.",
                        reply_markup=home_keyboard(),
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
                        reply_markup=home_keyboard(),
                    )
                elif payload.kind == "invalid":
                    bot.send_message(
                        chat_id,
                        "⚠️ Il link che hai usato non è valido, "
                        "ma sei comunque registrato: usa i "
                        "pulsanti qui sotto per iniziare.",
                        reply_markup=home_keyboard(),
                    )
                else:
                    bot.send_message(
                        chat_id,
                        "👋 Benvenuto! Usa i pulsanti qui sotto "
                        "per iniziare.",
                        reply_markup=home_keyboard(),
                    )
            return

        # Defensive auto-registration: a chat whose first message
        # is not /start is still added as free (once per process).
        if chat_id not in registered_chats:
            ensure_registered(message, chat_id)

        # Conversation mode takes precedence over the normal
        # commands: "conversation" (re)starts it, "stop" ends it,
        # and any other message — including words that are commands
        # outside the mode, like "ancora" — is a reply in the
        # conversation. The daily exercise also ends the mode
        # (see bot.run_morning_task). Reply-keyboard labels follow
        # the same rule: inside a conversation only Stop/Hint are
        # commands, home labels are conversation replies.
        try:
            in_conversation = (
                storage.get_conversation_status(chat_id) == CONVERSATION_STATUS
            )
        except Exception as e:
            logger.warning(
                "Could not read conversation status for chat %s: %s", chat_id, e
            )
            in_conversation = False

        if in_conversation:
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

        # Home reply-keyboard labels map to canonical commands.
        label_command = canonical_input(text)
        if label_command is not None:
            command = label_command

        if command in ("conversation", "/conversation"):
            send_chat_action(bot, chat_id, "typing")
            threading.Thread(
                target=start_conversation,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command in ("stop", "/stop"):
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
                reply_markup=home_keyboard(),
            )
            return

        if command in ("lezione", "lesson", "/lezione", "/lesson"):
            send_lesson_card(bot, chat_id)
            return

        if command in ("progress", "progresso", "/progress", "/progresso"):
            update_progress_card(bot, storage, chat_id)
            return

        if command in ("ancora", "/ancora"):
            send_chat_action(bot, chat_id, "typing")
            bot.reply_to(message, "🔄 Comando 'ancora' ricevuto. Avvio manuale del task mattutino...")
            threading.Thread(target=trigger_morning_task_fn,args=(chat_id,False), daemon=True).start()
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

        if command in ("context", "/context"):
            handle_context_command(bot, chat_id, storage)
            return

        if command in ("streak", "/streak"):
            streak, max_streak = get_streak(storage, chat_id=chat_id)
            if streak == 0:
                bot.send_message(chat_id, "📊 Non hai ancora iniziato nessuna streak. Scrivi 'ancora' per fare un esercizio!")
            else:
                msg = format_streak_message(streak, max_streak)
                bot.send_message(chat_id, msg.strip())
            update_progress_card(bot, storage, chat_id)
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
            bot.reply_to(message, "🃏 Preparazione delle flashcards dal contesto...")
            threading.Thread(
                target=handle_flashcards_command,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command == "test pay":
            handle_test_pay_command(bot, chat_id, access)
            return

        # Default fallback: Treat as a student exercise submission
        threading.Thread(
            target=handle_student_solution,
            args=(bot, chat_id, text, storage, gemini, message.message_id),
            daemon=True,
        ).start()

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
        handle_demo_callback(bot, call)

    # Progress-card / lesson-card inline buttons (ux: prefix).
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
        action = call.data[len(PROGRESS_CALLBACK_PREFIX):]
        bot.answer_callback_query(call.id)
        if chat_id not in registered_chats:
            # call.message was sent by the bot; the tapping user
            # is call.from_user.
            ensure_registered(
                call.message, chat_id,
                from_user=getattr(call, "from_user", None),
            )
        if action == "ancora":
            send_chat_action(bot, chat_id, "typing")
            bot.send_message(
                chat_id,
                "🔄 Avvio un nuovo esercizio...",
                reply_markup=home_keyboard(),
            )
            threading.Thread(
                target=trigger_morning_task_fn,
                args=(chat_id, False), daemon=True,
            ).start()
        elif action == "lezione":
            send_lesson_card(bot, chat_id)
        elif action == "quiz":
            start_demo_quiz(bot, chat_id)
        elif action == "conversation":
            send_chat_action(bot, chat_id, "typing")
            threading.Thread(
                target=start_conversation,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
        else:
            logger.warning("Ignoring unknown UX callback %r", call.data)
