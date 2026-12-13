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
    handle_conversation_reply,
    start_conversation,
    stop_conversation,
)
from services.access import AccessService, AccessTier, DefaultAccessService
from services.payment import PaymentService
from services.gemini import GeminiService
from services.tts import create_audio_buffer
from state import get_streak, format_streak_message, save_last_run_date
from services.pdf_guide import html_to_pdf_buffer

logger = logging.getLogger(__name__)

# Inputs recognised by on_text_message, as (input, description) pairs.
# The "?" help reply is built from this list, so keep it in sync with
# the dispatch branches in register_handlers below.
SUPPORTED_INPUTS = (
    ("?", "Mostra questo elenco dei comandi disponibili"),
    ("ancora", "Avvia manualmente un nuovo esercizio (task mattutino)"),
    ("audio", "Genera l'audio dell'esercizio del giorno"),
    ("context", "Mostra il contesto attuale di apprendimento (cella A10)"),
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


def handle_help_command(bot: TeleBot, chat_id: int | str) -> None:
    """Handles '?' request: sends the list of supported inputs."""
    bot.send_message(chat_id, format_supported_inputs())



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
    """Handles 'audio' request: translates Z10 context to German via Gemini, then generates TTS."""
    try:
        bot.send_message(chat_id, "🎙️ Elaborazione del testo con Gemini in corso...")
        exercise_text = storage.get_exercise()

        if not exercise_text:
            bot.send_message(chat_id, f"⚠️ La cella {settings.cell_exercise} è vuota, nessun testo da elaborare.")
            return

        prompt = Prompts.audio_translation(exercise_text)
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
        context_text = storage.get_context()

        if not context_text:
            bot.send_message(chat_id, f"⚠️ La cella {settings.cell_context} è vuota, impossibile generare il testo.")
            return

        prompt = Prompts.text_msg(context_text)
        text_reply = gemini.generate_content(prompt)

        if not text_reply:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta per il testo.")
            return

        final_msg = (
            f"{text_reply}"
        )
        bot.send_message(chat_id, final_msg, parse_mode="HTML")
    except Exception as e:
        logger.error("Error generating text: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione del testo: {e}")

def handle_flashcards_command(bot: TeleBot, chat_id: int | str, storage: StorageService, gemini: GeminiService) -> None:
    """Handles 'flashcards' request: generates HTML spoiler flashcards from cell A10."""
    try:
        bot.send_message(chat_id, "🃏 Generazione delle Flashcards interattive in corso...")
        context_text = storage.get_context()

        if not context_text:
            bot.send_message(chat_id, f"⚠️ La cella {settings.cell_context} è vuota, impossibile generare le flashcards.")
            return

        prompt = Prompts.flashcards(context_text)
        flashcards_reply = gemini.generate_content(prompt)

        if not flashcards_reply:
            bot.send_message(chat_id, "⚠️ Gemini non ha restituito alcuna risposta per le flashcards.")
            return

        final_msg = (
            f"🃏 <b>Le tue Flashcards Interattive:</b>\n"
            f"<i>(Clicca sui testi nascosti per svelare la traduzione)</i>\n\n"
            f"{flashcards_reply}"
        )
        bot.send_message(chat_id, final_msg, parse_mode="HTML")
    except Exception as e:
        logger.error("Error generating flashcards: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore durante la creazione delle flashcards: {e}")


def handle_context_command(bot: TeleBot, chat_id: int | str, storage: StorageService) -> None:
    """Handles 'context' request: retrieves current learning summary from cell A10."""
    try:
        context_text = storage.get_context()
        if not context_text:
            bot.send_message(chat_id, f"⚠️ La cella {settings.cell_context} è attualmente vuota.")
        else:
            send_long_message(chat_id=chat_id, bot=bot, text=f"📚 **Contesto attuale (Cella {settings.cell_context}):**\n\n{context_text}")
    except Exception as e:
        logger.error("Error fetching context: %s", e)
        bot.send_message(chat_id, f"⚠️ Errore nel recupero del contesto: {e}")


def handle_student_solution(
    bot: TeleBot,
    chat_id: int | str,
    solution_text: str,
    storage: StorageService,
    gemini: GeminiService,
    reply_to_message_id: int | None = None,
) -> None:
    """Handles student exercise submissions: compares against cell Z10 and returns teacher feedback."""
    try:
        exercise_context = storage.get_exercise()
        logger.info("Correction request received from chat %s. Exercise length: %d", chat_id, len(exercise_context))

        prompt = Prompts.exercise_correction(
            exercise_context=exercise_context,
            student_answer=solution_text,
        )
        correction_reply = gemini.generate_content(prompt)
        send_long_message(bot=bot, chat_id=chat_id, text=correction_reply, parse_mode="HTML")

        # Update streak: the student actually did the exercise today
        from datetime import datetime
        from config import settings as cfg
        today_str = datetime.now(cfg.timezone).strftime("%Y-%m-%d")
        save_last_run_date(storage, today_str)
        streak, max_streak = get_streak(storage)
        streak_msg = format_streak_message(streak, max_streak)
        if streak_msg:
            bot.send_message(chat_id, streak_msg.strip())

        # Step 2: scheda approfondita in HTML -> PDF -> Telegram
        try:
            bot.send_message(chat_id, "📘 Sto preparando il PDF di approfondimento sugli errori e sulla grammatica...")
            html_prompt = Prompts.correction_study_guide_html(
                exercise_context=exercise_context,
                student_answer=solution_text,
                correction_reply=correction_reply,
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
    """Handles 'test pay': a test feature reserved for paying chats.

    Paying chats get the test feature; any other plan gets a message
    explaining that the feature is for paying customers and that
    their current plan is different.
    """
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

    @bot.message_handler(func=lambda msg: bool(msg.text and msg.text.strip()))
    def on_text_message(message: Message):
        text = message.text.strip()
        command = text.lower()
        chat_id = message.chat.id
        logger.info("Message received from %s: '%s'", chat_id, text)

        # Access guard: the access service decides, from the chat_id,
        # whether this chat may use the bot at all. Blocked chats get
        # no feature; free and paying chats continue below.
        tier = access.get_tier(chat_id)
        if tier is AccessTier.BLOCKED:
            logger.warning("Blocked message from chat_id %s. Ignoring.", chat_id)
            bot.reply_to(message, "⛔ Non sei autorizzato ad usare questo bot.")
            return

        # Conversation mode takes precedence over the normal
        # commands: "conversation" (re)starts it, "stop" ends it,
        # and any other message — including words that are commands
        # outside the mode, like "ancora" — is a reply in the
        # conversation. The daily exercise also ends the mode
        # (see bot.run_morning_task).
        if command in ("conversation", "/conversation"):
            threading.Thread(
                target=start_conversation,
                args=(bot, chat_id, storage, gemini),
                daemon=True,
            ).start()
            return

        if command in ("stop", "/stop"):
            stop_conversation(bot, chat_id, storage)
            return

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
            threading.Thread(
                target=handle_conversation_reply,
                args=(bot, chat_id, text, storage, gemini),
                daemon=True,
            ).start()
            return

        if text == "?" or command in ("/help", "help"):
            bot.reply_to(message, format_supported_inputs())
            return

        if command in ("ancora", "/ancora"):
            bot.reply_to(message, "🔄 Comando 'ancora' ricevuto. Avvio manuale del task mattutino...")
            threading.Thread(target=trigger_morning_task_fn,args=(chat_id,False), daemon=True).start()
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
            streak, max_streak = get_streak(storage)
            if streak == 0:
                bot.send_message(chat_id, "📊 Non hai ancora iniziato nessuna streak. Scrivi 'ancora' per fare un esercizio!")
            else:
                msg = format_streak_message(streak, max_streak)
                bot.send_message(chat_id, msg.strip())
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
