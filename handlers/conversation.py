"""
Conversation exercise mode ("conversation" / "stop").

Flow:
- The user types ``conversation``: the chat's status becomes
  ``CONVERSATION`` (stored through the storage service, per chat
  in Oracle) and the stored history
  is reset. Gemini introduces a real-life scenario and a fake
  person to talk to, then that person's first German sentence
  is sent as audio with the written sentence + Italian
  translation hidden in a Telegram spoiler, so the user listens
  first and can tap to reveal the text.
- While in conversation mode, every message except
  ``conversation`` (restart with a new scenario), ``stop`` and
  ``/start`` is a reply in the conversation — including words
  that are commands outside the mode, such as ``traduzione``.
  Gemini replies as a German teacher correcting the user's
  sentence, plus the fake person's next sentence as audio with
  hidden translation.
- ``stop`` ends the mode: status back to idle and the 8
  pinned home buttons are restored below the input.
  The automatic morning exercise does NOT end it: it arrives
  with an inline "Comincia traduzione" button and only that
  tap (or exiting) leaves the mode. A manual ``traduzione``
  run inside the mode is a reply.
- Only the last 7 messages are kept in the stored history
  (enforced by the storage implementations).

History entries are dicts with ``role`` ("scenario", "assistant"
or "user") and ``text``; assistant entries also carry the
Italian translation in ``text_it``.
"""
import html
import json
import logging
import random
import re

from prompts.templates import Prompts
from services.gemini import GeminiService
from services.storage import CONVERSATION_STATUS, StorageService
from services.tts import create_audio_buffer, transcode_mp3_to_ogg_opus
from services.warnings import record_warning_if_needed
from services.telegram_ux import (
    conversation_keyboard,
    keyboard_for,
    send_chat_action,
    restore_progress_card,
    update_progress_card,
)

logger = logging.getLogger(__name__)

# Real-life situations Gemini can build a scenario around.
# Scenario seeds, picked at random at conversation start.
# Federico, 2026-12-23: only service scenarios (bar, clinic)
# get boring over time, so about half are open discussions
# about a random topic with a curious peer instead.
SCENARIO_HINTS = (
    # Everyday situations with a concrete goal.
    "Un caffè a Zurigo: la barista accoglie il cliente al bancone.",
    "La stazione centrale: un'impiegata aiuta un viaggiatore a comprare un biglietto.",
    "Un supermercato: un commesso aiuta un cliente che cerca un prodotto.",
    "Dal medico: la segretaria fissa un appuntamento e chiede i sintomi.",
    "In ufficio: un collega fa due chiacchiere durante la pausa caffè.",
    "Una panetteria al mattino: la panettiera prende l'ordinazione.",
    "Un hotel: il receptionist fa il check-in di un ospite.",
    "Per strada: un passante dà indicazioni per arrivare alla stazione.",
    "Un negozio di abbigliamento: una commessa aiuta a scegliere una giacca.",
    "Al ristorante: il cameriere prende l'ordinazione del cliente.",
    "In farmacia: la farmacista chiede cosa serve e consiglia un rimedio.",
    "Dal parrucchiere: il parrucchiere chiede come tagliare i capelli.",
    "In biblioteca: la bibliotecaria aiuta a trovare un libro e spiega il prestito.",
    "Un'officina: il meccanico spiega il problema della bicicletta e il costo.",
    "Al mercato: un venditore presenta frutta e verdura di stagione.",
    "In palestra: un istruttore chiede gli obiettivi e propone un allenamento.",
    # Open discussions about a random topic.
    "Due amici al parco parlano del tempo e delle stagioni preferite.",
    "Un vicino di casa curioso chiede dei viaggi fatti e di quelli sognati.",
    "Una collega racconta il suo hobby e chiede dei tuoi interessi.",
    "Due conoscenti al treno discutono di film e serie TV recenti.",
    "Un amico appassionato di cucina parla di piatti italiani e tedeschi.",
    "Una studentessa in biblioteca parla di lingue e di come si imparano.",
    "Due amici parlano di sport: praticarlo, guardarlo, squadre preferite.",
    "Un collega più anziano racconta com'era la vita prima degli smartphone.",
    "Una vicina parla della vita in città contro la vita in campagna.",
    "Due amici discutono di musica: concerti, strumenti, canzoni preferite.",
    "Un conoscente al caffè parla del suo lavoro e chiede del tuo.",
    "Una amica racconta la sua infanzia e chiede della tua.",
    "Due amici pianificano un fine settimana in montagna o al lago.",
    "Un vicino parla di animali domestici e chiede se ne hai.",
    "Una collega discute di tecnologia e intelligenza artificiale nella vita quotidiana.",
    "Due amici parlano di sogni e progetti per i prossimi anni.",
    "Un conoscente in libreria chiede che libri leggi e consiglia i suoi.",
    "Una amica parla di feste e tradizioni in Italia e in Svizzera.",
)

_FALLBACK_INTRO = (
    "🎭 Nuova conversazione! Sei in un caffè a Zurigo e Lena, la "
    "barista, ti accoglie al bancone. Rispondile in tedesco!"
)
_FALLBACK_FIRST_DE = "Guten Morgen! Was darf es sein?"
_FALLBACK_FIRST_IT = "Buongiorno! Cosa desidera?"


def parse_gemini_json(text: str) -> dict | None:
    """Parses Gemini's JSON answer, tolerating code fences/prose.

    Returns None when no JSON object can be extracted, so callers
    can fall back gracefully instead of crashing.
    """
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except (ValueError, TypeError):
        pass
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start:end + 1])
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None
    return None


def format_hidden_sentence(german: str, italian: str) -> str:
    """Written sentence + translation, hidden behind a spoiler."""
    return (
        "🎧 Ascolta la frase e rispondi in tedesco. "
        "Tocca il testo nascosto solo se vuoi leggerla:\n"
        f"<tg-spoiler>🇩🇪 {html.escape(german)}\n"
        f"🇮🇹 {html.escape(italian)}</tg-spoiler>"
    )


def send_sentence_audio(bot, chat_id, german: str, italian: str, voice: str | None = None, slow: bool = False) -> None:
    """Sends the German sentence as audio with hidden written version.

    Reuses the existing gTTS mechanism (services.tts), then
    transcodes MP3 to OGG/Opus and sends a voice note:
    send_audio files join Telegram's music playlist and
    auto-play old sentences after the current one (Federico,
    2026-12-22). If transcoding or voice sending fails, falls
    back to send_audio; if audio generation itself fails, the
    hidden written version is sent as text instead, so the
    conversation never breaks.
    """
    caption = format_hidden_sentence(german, italian)
    send_chat_action(bot, chat_id, "upload_voice")
    try:
        audio_buf = create_audio_buffer(
            german, lang="de", filename="conversazione.mp3",
            voice=voice, slow=slow,
        )
        voice_buf = transcode_mp3_to_ogg_opus(audio_buf)
        if voice_buf is not None:
            try:
                bot.send_voice(
                    chat_id, voice_buf, caption=caption,
                    parse_mode="HTML",
                    reply_markup=conversation_keyboard(),
                )
                return
            except Exception as e:
                logger.warning(
                    "send_voice failed, falling back to audio: %s", e)
                audio_buf.seek(0)
        bot.send_audio(
            chat_id, audio_buf, caption=caption, parse_mode="HTML",
            reply_markup=conversation_keyboard(),
        )
    except Exception as e:
        logger.error("Failed to send conversation audio: %s", e)
        bot.send_message(
            chat_id, caption, parse_mode="HTML",
            reply_markup=conversation_keyboard(),
        )


def _user_level(storage: StorageService, chat_id=None) -> str | None:
    """User's CEFR level for prompt framing (None = A1 fallback)."""
    try:
        return storage.get_user_level(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read user level for chat %s: %s", chat_id, e,
        )
        return None


def _learning_context(storage: StorageService, chat_id=None) -> str:
    try:
        try:
            return storage.get_context(chat_id) or ""
        except TypeError:
            # Legacy storage/fake without chat_id parameter.
            return storage.get_context() or ""
    except Exception as e:
        logger.warning("Could not read learning context: %s", e)
        return ""


def start_conversation(bot, chat_id, storage: StorageService, gemini: GeminiService) -> None:
    """Enters conversation mode: status, scenario intro, first audio sentence.

    Re-typing "conversation" while already in the mode restarts
    with a new scenario and a fresh history.
    """
    try:
        storage.set_conversation_status(chat_id, CONVERSATION_STATUS)
        storage.set_conversation_history(chat_id, [])

        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.conversation_start(
            context=_learning_context(storage, chat_id),
            scenario_hint=random.choice(SCENARIO_HINTS),
            level=_user_level(storage, chat_id),
        )
        data = parse_gemini_json(gemini.generate_content(prompt)) or {}

        intro = str(data.get("scenario_intro_it") or "").strip() or _FALLBACK_INTRO
        person_name = str(data.get("person_name") or "").strip()
        person_role = str(data.get("person_role_it") or "").strip()
        first_de = str(data.get("first_sentence_de") or "").strip() or _FALLBACK_FIRST_DE
        first_it = str(data.get("first_sentence_it") or "").strip() or _FALLBACK_FIRST_IT
        # Hidden conversation arc (Federico, 2026-12-22: the
        # conversation was hard to develop after a couple of
        # messages): goal + open thread ride in history and
        # are fed back every turn; never shown to the student.
        person_voice = str(data.get("person_voice") or "").strip().lower()
        if person_voice not in ("f", "m"):
            person_voice = None
        goal = str(data.get("conversation_goal") or "").strip()
        open_thread = str(data.get("open_thread") or "").strip()

        scenario_text = intro
        if person_name:
            scenario_text += f" (Persona: {person_name}"
            scenario_text += f", {person_role})" if person_role else ")"

        bot.send_message(
            chat_id,
            f"🎭 <b>Modalità conversazione</b>\n\n{html.escape(intro)}\n\n"
            "Rispondi in tedesco ai messaggi audio. "
            "Usa il pulsante <b>⏹ Chiudi conversazione</b> qui sotto "
            "quando vuoi uscire (oppure scrivi <b>stop</b>).",
            parse_mode="HTML",
            reply_markup=conversation_keyboard(),
        )
        send_sentence_audio(
            bot, chat_id, first_de, first_it, voice=person_voice)

        scenario_entry = {"role": "scenario", "text": scenario_text}
        if goal:
            scenario_entry["conversation_goal"] = goal
        if person_voice:
            scenario_entry["person_voice"] = person_voice
        assistant_entry = {
            "role": "assistant", "text": first_de, "text_it": first_it}
        if open_thread:
            assistant_entry["open_thread"] = open_thread
        storage.set_conversation_history(chat_id, [
            scenario_entry, assistant_entry,
        ])
        logger.info("Conversation mode started for chat %s.", chat_id)
    except Exception as e:
        logger.error("Failed to start conversation for chat %s: %s", chat_id, e)
        # Do not leave the chat stuck in a mode that never started.
        try:
            # Only reset if still in conversation: the user
            # may have switched mode while start was running,
            # and clearing would overwrite that newer status.
            current = ""
            try:
                current = storage.get_user_status(chat_id) or ""
            except Exception:
                current = storage.get_conversation_status(chat_id) or ""
            if str(current).strip().upper() == CONVERSATION_STATUS:
                storage.set_conversation_status(chat_id, "")
                storage.set_conversation_history(chat_id, [])
        except Exception:
            logger.exception("Failed to reset conversation state for chat %s.", chat_id)
        bot.send_message(
            chat_id,
            "⚠️ Non sono riuscito ad avviare la conversazione. Riprova con 'conversation'.",
            reply_markup=keyboard_for(storage, chat_id),
        )



def _normalise_correction_html(text: str) -> str:
    """Make model HTML safe for Telegram.

    Telegram HTML has no <br>: a reply containing it fails to
    parse and the plain-text fallback showed the raw tags to
    the student (Federico, 2026-12-23). Convert <br> variants
    to newlines so the HTML send succeeds.
    """
    return re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)


def _render_correction(data: dict) -> str:
    """Render the three-part correction deterministically.

    Gemini supplies plain-text fields only; layout and HTML
    live here so model-invented markup cannot break display:
    1. corrected sentence, 2. error explanation,
    3. best possible reply. Falls back to the legacy
    correction_it field when the new fields are missing.
    """
    correction_de = str(data.get("correction_de") or "").strip()
    explanation_it = str(data.get("explanation_it") or "").strip()
    best_reply_de = str(data.get("best_reply_de") or "").strip()
    best_reply_it = str(data.get("best_reply_it") or "").strip()
    if not (correction_de or explanation_it or best_reply_de):
        legacy = str(data.get("correction_it") or "").strip()
        return _normalise_correction_html(legacy)
    parts = []
    if correction_de:
        parts.append(
            f"<b>Correzione:</b>\n<i>{html.escape(correction_de)}</i>")
    if explanation_it:
        parts.append(
            f"<b>Spiegazione:</b>\n{html.escape(explanation_it)}")
    if best_reply_de:
        block = (
            "<b>Risposta migliore:</b>\n"
            f"<i>{html.escape(best_reply_de)}</i>")
        if best_reply_it:
            block += f"\n({html.escape(best_reply_it)})"
        parts.append(block)
    return "\n\n".join(parts)

def handle_conversation_reply(bot, chat_id, text: str, storage: StorageService, gemini: GeminiService) -> None:
    """One conversation turn: teacher correction, then next audio sentence."""
    try:
        history = storage.get_conversation_history(chat_id)
        send_chat_action(bot, chat_id, "typing")
        prompt = Prompts.conversation_reply(
            context=_learning_context(storage, chat_id),
            history_json=json.dumps(history, ensure_ascii=False),
            student_answer=text,
            level=_user_level(storage, chat_id),
        )
        raw_reply = gemini.generate_content(prompt)
        data = parse_gemini_json(raw_reply)

        if data is None:
            # Unparseable answer: send it as the correction and
            # skip the audio, rather than crashing or staying silent.
            logger.warning("Unparseable conversation reply from Gemini; sending raw text.")
            if raw_reply and raw_reply.strip():
                bot.send_message(
                    chat_id, raw_reply.strip(),
                    reply_markup=conversation_keyboard(),
                )
            else:
                bot.send_message(
                    chat_id,
                    "⚠️ Gemini non ha restituito alcuna risposta. Riprova!",
                    reply_markup=conversation_keyboard(),
                )
            history = history + [{"role": "user", "text": text}]
            storage.set_conversation_history(chat_id, history)
            return

        record_warning_if_needed(
            storage, chat_id, "conversation",
            json.dumps(history, ensure_ascii=False), text,
            data.get("warning"))
        correction = _render_correction(data)
        next_de = str(data.get("next_sentence_de") or "").strip()
        next_it = str(data.get("next_sentence_it") or "").strip()
        open_thread = str(data.get("open_thread") or "").strip()

        if correction:
            try:
                bot.send_message(
                    chat_id, correction, parse_mode="HTML",
                    reply_markup=conversation_keyboard(),
                )
            except Exception as e:
                logger.warning("Correction HTML send failed (%s); plain fallback.", e)
                plain = html.unescape(
                    re.sub(r"<[^>]+>", "", correction))
                bot.send_message(
                    chat_id, plain,
                    reply_markup=conversation_keyboard(),
                )
        if next_de:
            person_voice = next(
                (e.get("person_voice") for e in history
                 if isinstance(e, dict)
                 and e.get("role") == "scenario"),
                None)
            send_sentence_audio(
                bot, chat_id, next_de, next_it,
                voice=person_voice)

        assistant_entry = {
            "role": "assistant", "text": next_de, "text_it": next_it}
        if open_thread:
            assistant_entry["open_thread"] = open_thread
        history = history + [
            {"role": "user", "text": text},
            assistant_entry,
        ]
        storage.set_conversation_history(chat_id, history)
    except Exception as e:
        logger.error("Conversation reply failed for chat %s: %s", chat_id, e)
        bot.send_message(
            chat_id,
            "⚠️ Errore nella conversazione. Riprova, oppure tocca "
            "'⏹ Chiudi conversazione' per uscire.",
            reply_markup=conversation_keyboard(),
        )


def handle_conversation_hint(bot, chat_id, storage: StorageService) -> None:
    """Reveals the last assistant sentence + translation (no AI call).

    The Hint button on the conversation keyboard: the written
    sentence is already hidden in the audio caption spoiler, so
    this is a deterministic replay from stored history.
    """
    try:
        history = storage.get_conversation_history(chat_id)
    except Exception as e:
        logger.warning("Could not read history for hint %s: %s", chat_id, e)
        history = []
    for entry in reversed(history or []):
        if entry.get("role") == "assistant" and entry.get("text"):
            german = str(entry["text"])
            italian = str(entry.get("text_it") or "")
            text = f"💡 <b>Aiuto</b>\n🇩🇪 {html.escape(german)}"
            if italian:
                text += f"\n🇮🇹 {html.escape(italian)}"
            bot.send_message(
                chat_id, text, parse_mode="HTML",
                reply_markup=conversation_keyboard(),
            )
            return
    bot.send_message(
        chat_id,
        "💡 Nessuna frase da rivelare: ascolta l'audio e prova a rispondere!",
        reply_markup=conversation_keyboard(),
    )


def handle_conversation_slow(bot, chat_id, storage: StorageService) -> None:
    """Replays the last assistant sentence much slower (no AI call).

    The Più lento button (Federico, 2026-12-24): normal speed
    is sometimes too quick for his level. Deterministic replay
    from stored history, same person voice, edge rate -35%
    (gTTS slow fallback). History is not changed: the student
    still answers the same sentence.
    """
    try:
        history = storage.get_conversation_history(chat_id)
    except Exception as e:
        logger.warning("Could not read history for slow %s: %s", chat_id, e)
        history = []
    person_voice = next(
        (e.get("person_voice") for e in (history or [])
         if isinstance(e, dict) and e.get("role") == "scenario"),
        None)
    for entry in reversed(history or []):
        if entry.get("role") == "assistant" and entry.get("text"):
            send_sentence_audio(
                bot, chat_id, str(entry["text"]),
                str(entry.get("text_it") or ""),
                voice=person_voice, slow=True)
            return
    bot.send_message(
        chat_id,
        "🐢 Nessuna frase da rallentare: ascolta l'audio e prova a rispondere!",
        reply_markup=conversation_keyboard(),
    )


def stop_conversation(bot, chat_id, storage: StorageService) -> bool:
    """Handles "stop": leaves conversation mode, or explains there is none.

    Returns True when a conversation was active. History is
    cleared together with the status, so the next conversation
    starts clean.
    """
    try:
        active = storage.get_conversation_status(chat_id) == CONVERSATION_STATUS
    except Exception as e:
        logger.error("Could not read conversation status for chat %s: %s", chat_id, e)
        active = False
    if not active:
        bot.send_message(
            chat_id,
            "💬 Nessuna conversazione attiva. Scrivi 'conversation' per iniziarne una!",
            reply_markup=keyboard_for(storage, chat_id),
        )
        return False
    storage.set_conversation_status(chat_id, "")
    storage.set_conversation_history(chat_id, [])
    # Card ensured silently first (edit + re-pin existing,
    # no fresh "progressi" message), home buttons last.
    restore_progress_card(bot, storage, chat_id)
    bot.send_message(
        chat_id,
        "👋 Conversazione terminata. Ottimo lavoro! "
        "Scrivi 'conversation' quando vuoi fare un'altra chiacchierata in tedesco.",
        reply_markup=keyboard_for(storage, chat_id),
    )
    logger.info("Conversation mode stopped for chat %s.", chat_id)
    return True


