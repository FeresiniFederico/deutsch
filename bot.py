"""
Main entry point for the German Learning Telegram Bot.
"""
import json
import socket
import threading
import logging
from dataclasses import dataclass
from datetime import datetime
from telebot import TeleBot
from telebot.types import Update
from apscheduler.schedulers.background import BackgroundScheduler

from config import format_time_of_day, settings, logger
from state import get_last_run_date, save_last_run_date
from prompts import Prompts
from services import (
    GeminiService,
    create_default_access_service,
    create_default_storage,
)
from handlers import register_handlers, send_long_message
from services.website import start_website_server, stop_website_server
from services.web_payments import WebPayments, WebPaymentsConfig
from services.telegram_webhook import (
    DatabaseDuplicateGuard,
    TelegramWebhook,
)
from services.admin_logs import parse_logs_command, try_handle_admin_update
from services.rate_limit import PerChatRateLimiter
from services.word_of_day import (
    ensure_word_pool,
    generate_word_message,
    send_word_message,
    take_pool_word,
)
from services.exercise_text import (
    clean_exercise_text,
    has_enough_german_glosses,
    is_probably_german,
    parse_exercise_reply,
)
from services.word_list import (
    EXERCISE_WORD_COUNT,
    format_word_entries,
    sample_context_words,
)
from services.storage import TRADUZIONE_STATUS
from services.telegram_ux import (
    comincia_traduzione_markup,
    setup_bot_commands,
    traduzione_keyboard,
    update_progress_card,
)

# Service instances
# Storage is Oracle Autonomous Database only (multi-user), via
# the StorageService interface. Missing Oracle configuration
# raises StorageConfigError here at import: the process exits,
# systemd restarts it, /healthz stays down -- fail closed,
# never serve stale state from a fallback backend. Access
# tiers come from the DB; both share one connection pool.
storage_service = create_default_storage()
access_service = create_default_access_service(storage_service)
gemini_service = GeminiService()
bot = TeleBot(settings.telegram_token)


class EmptyLearningContextError(ValueError):
    """The learning context is empty; no exercise can be built.

    Raised instead of failing silently: an empty context used
    to swallow "ancora" with no reply at all (2026-12-14).
    Callers notify the user (morning send / traduzione) or record
    a failed next-exercise generation (retried on trigger).
    """


@dataclass
class DailyContent:
    """One user's daily word + exercise, generated or stored."""

    exercise_text: str
    word: str | None = None
    word_message: str | None = None
    level: str | None = None


def generate_daily_content(
    chat_id,
    *,
    today_str: str,
    include_word: bool,
) -> DailyContent:
    """Generates one user's daily exercise (+ word of the day).

    Generation only -- nothing is sent and no context is
    updated here, so the same code serves async next-exercise
    generation (store the result) and the synchronous
    fallback at send time. Raises
    EmptyLearningContextError on an empty context and whatever
    Gemini raises on failure; a word-of-the-day failure never
    blocks the exercise (the content simply has no word).
    """
    # Learning context for this chat (Oracle: common level word
    # list + personal word-list blob).
    context_text = storage_service.get_context(chat_id)
    if not context_text or not str(context_text).strip():
        raise EmptyLearningContextError(
            f"learning context for chat {chat_id} is empty"
        )

    # The prompt is framed as certificate-exam preparation for
    # the user's level from the DB (users.level_code, fallback
    # A1). The teacher sentence is
    # added at prompt assembly, never stored in the word-list
    # context.
    try:
        level = storage_service.get_user_level(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read user level for chat %s: %s", chat_id, e,
        )
        level = None

    # Only 20 sampled words go to the LLM, never the whole
    # context: the full list is large and mostly German, which
    # made Gemini write the exercise in German instead of
    # Italian (Federico, 2026-12-20). Unparseable context
    # (no word = translation lines) falls back to its first
    # 20 non-empty lines, so the prompt stays bounded anyway.
    sampled = sample_context_words(
        context_text, count=EXERCISE_WORD_COUNT)
    if sampled:
        words_block = format_word_entries(sampled)
    else:
        words_block = "\n".join(
            line for line in str(context_text).splitlines()
            if line.strip()
        )[:2000]
    logger.info(
        "Exercise prompt for chat %s: %d sampled words "
        "(context %d chars).",
        chat_id, len(sampled), len(str(context_text)),
    )

    # Structured JSON reply, validated: a clearly German,
    # empty/unparseable, or sparsely glossed text is retried
    # once with an explicit correction note and the same
    # sampled words; a second failure raises, so callers
    # notify / record the failure instead of sending a German
    # "exercise" or one missing the German equivalents after
    # its nouns, verbs and adjectives.
    exercise_text = ""
    retry_note = ""
    for attempt in (1, 2):
        prompt = Prompts.daily_exercise(
            context=words_block, level=level,
            retry_note=retry_note,
        )
        gemini_reply = gemini_service.generate_content(prompt)
        candidate = parse_exercise_reply(
            str(gemini_reply or "").partition(
                "--- ECCO IL RIASSUNTO ---")[0])
        candidate = clean_exercise_text(candidate)
        if candidate and not is_probably_german(candidate) \
                and has_enough_german_glosses(candidate):
            exercise_text = candidate
            break
        if candidate and not is_probably_german(candidate):
            reason = "too few German glosses"
            retry_note = (
                "Il tentativo precedente non era valido: "
                "mancavano quasi tutti gli equivalenti "
                "tedeschi tra parentesi. Riscrivi il testo IN "
                "ITALIANO mettendo l'equivalente tedesco tra "
                "parentesi dopo OGNI sostantivo (articolo + "
                "nominativo singolare), OGNI verbo "
                "(infinito) e OGNI aggettivo (forma base), "
                "senza limite di numero, e rispondi solo con "
                "il JSON richiesto."
            )
        else:
            reason = "empty or German text"
            retry_note = (
                "Il tentativo precedente non era valido: il "
                "testo era in tedesco o vuoto. Scrivi il testo "
                "IN ITALIANO, usando le traduzioni italiane "
                "delle parole elencate, con l'equivalente "
                "tedesco tra parentesi dopo ogni sostantivo, "
                "verbo e aggettivo, e rispondi solo con il "
                "JSON richiesto."
            )
        logger.warning(
            "Exercise attempt %d for chat %s rejected "
            "(%s): %.120r",
            attempt, chat_id, reason, candidate,
        )
    if not exercise_text:
        raise ValueError(
            f"Gemini returned no valid Italian exercise text "
            f"for chat {chat_id}"
        )

    # Word of the day: generated after the exercise so a Gemini
    # failure above cannot leave a word with no exercise; its
    # own failure never blocks the exercise. Skipped when
    # today's word was already sent (morning retry after the
    # exercise failed, or a re-run later the same day).
    word = None
    word_message = None
    if include_word:
        word, word_message = generate_word_of_day(
            chat_id, today_str=today_str, level=level,
        )

    return DailyContent(
        exercise_text=exercise_text,
        word=word,
        word_message=word_message,
        level=level,
    )


def generate_word_of_day(chat_id, *, today_str: str, level=None):
    """Morning word of the day only; (word, message) or (None, None).

    Separate from exercise generation: the exercise is usually
    already stored ready (next_exercise), so the word is the
    only morning generation left. Failure never blocks the
    exercise; skipped when today's word was already sent.
    """
    try:
        last = storage_service.get_last_word_of_day(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read last word for chat %s: %s", chat_id, e,
        )
        last = None
    if last and last[1] == today_str:
        logger.info(
            "Word of the day already sent today for chat %s; "
            "not generating another.", chat_id,
        )
        return None, None
    pooled = take_pool_word(
        storage_service, gemini_service, chat_id, today_str,
    )
    if pooled is not None:
        return pooled
    if level is None:
        try:
            level = storage_service.get_user_level(chat_id)
        except Exception:
            level = None
    try:
        return generate_word_message(
            gemini_service, level,
            avoid_word=last[0] if last else None,
            title="Parola del giorno",
        )
    except Exception as e:
        logger.warning(
            "Word of the day generation failed for chat %s "
            "(exercise still sent): %s", chat_id, e,
        )
        return None, None


# --- Always-ready next exercise ----------------------------------
# After a user replies to an exercise (correction flow) or
# consumes one (morning send / traduzione), the following exercise
# is generated asynchronously and stored in next_exercise, so
# the next request is served instantly. This replaces the
# 04:00 pre-generation job. Duplicate guard: one in-flight
# generation per chat in this process, plus a ready-row check
# before generating. Failure is logged + recorded; the next
# trigger retries, and consumption falls back to synchronous
# generation -- never an empty/silent reply.

_next_gen_lock = threading.Lock()
_next_gen_inflight: set = set()


def _generate_and_store_next(chat_id) -> None:
    try:
        existing = storage_service.get_next_exercise(chat_id)
        if existing and str(existing.get("status") or "").lower() == "ready" \
                and str(existing.get("exercise_text") or "").strip():
            return
        now = datetime.now(settings.timezone)
        content = generate_daily_content(
            chat_id,
            today_str=now.strftime("%Y-%m-%d"),
            include_word=False,
        )
        storage_service.save_next_exercise(
            chat_id, content.exercise_text,
        )
        logger.info("Next exercise ready in DB for chat %s.", chat_id)
    except Exception as e:
        logger.error(
            "Next-exercise generation failed for chat %s: %s "
            "(retried on next trigger; consumption falls back "
            "to on-demand generation).", chat_id, e,
        )
        try:
            storage_service.mark_next_exercise_failed(chat_id, str(e))
        except Exception as mark_err:
            logger.warning(
                "Could not record next-exercise failure for "
                "chat %s (migration 0010 applied?): %s",
                chat_id, mark_err,
            )
    finally:
        with _next_gen_lock:
            _next_gen_inflight.discard(chat_id)


def ensure_next_exercise_async(chat_id) -> bool:
    """Kicks async next-exercise generation; True if started.

    No-op when a generation for this chat is already in
    flight. Never blocks or raises into the caller (correction reply,
    morning send, traduzione).
    """
    with _next_gen_lock:
        if chat_id in _next_gen_inflight:
            return False
        _next_gen_inflight.add(chat_id)
    threading.Thread(
        target=_generate_and_store_next, args=(chat_id,),
        daemon=True, name=f"next-exercise-{chat_id}",
    ).start()
    return True


def _ready_stored_content(chat_id, today_str: str):
    """(DailyContent, source) from DB, or (None, None).

    Source "next" = next_exercise slot; "legacy" = a ready
    daily_pregenerated row for today left by the old 04:00
    job (transition fallback, read once). DB errors degrade
    to None so the caller generates on demand.
    """
    try:
        level = storage_service.get_user_level(chat_id)
    except Exception:
        level = None
    try:
        row = storage_service.get_next_exercise(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read next exercise for chat %s "
            "(migration 0010 applied?); falling back: %s",
            chat_id, e,
        )
        row = None
    if row and str(row.get("status") or "").lower() == "ready" \
            and str(row.get("exercise_text") or "").strip():
        return DailyContent(
            exercise_text=str(row["exercise_text"]).strip(),
            level=level,
        ), "next"
    try:
        row = storage_service.get_pregenerated(chat_id, today_str)
    except Exception:
        row = None
    if row and str(row.get("status") or "").lower() == "ready" \
            and str(row.get("exercise_text") or "").strip():
        return DailyContent(
            exercise_text=str(row["exercise_text"]).strip(),
            word=row.get("word"),
            word_message=row.get("word_message"),
            level=level,
        ), "legacy"
    return None, None


def _clear_consumed(chat_id, today_str: str, source) -> None:
    """Clears the consumed slot and queues the following one."""
    try:
        if source == "next":
            storage_service.clear_next_exercise(chat_id)
        elif source == "legacy":
            storage_service.mark_pregenerated_sent(chat_id, today_str)
    except Exception as e:
        logger.warning(
            "Could not clear consumed exercise for chat %s: %s",
            chat_id, e,
        )
    ensure_next_exercise_async(chat_id)


def send_daily_content(
    chat_id,
    content: DailyContent,
    *,
    today_str: str,
    is_auto: bool,
) -> None:
    """Sends generated/stored daily content to one chat.

    Order: word of the day first, then the exercise (the
    established morning order). A word failure is logged and
    never blocks the exercise. Raises only when the exercise
    itself cannot be sent; everything after a successful
    exercise send (storing the current exercise, mode
    status, streak/last-run) is best-effort with logging, so
    a storage hiccup after delivery cannot cause a duplicate
    exercise on retry.

    Automatic (morning) send by current mode status:
    - already traduzione: unchanged workflow;
    - idle (empty status): status becomes traduzione, so
      opening the chat looks exactly like tapping the
      Traduzione button (traduzione keyboard last);
    - any other mode (lezioni/conversazione): status is
      NOT changed and that mode is not cleaned up; the
      exercise is followed by an inline "Comincia
      traduzione" button whose callback is the Traduzione
      button path (switch mode, resend this exercise).
    Manual traduzione always lands in traduzione mode.
    """
    status = ""
    if is_auto:
        try:
            raw = storage_service.get_user_status(chat_id)
            status = raw.strip().upper() if isinstance(raw, str) else ""
        except Exception as e:
            logger.warning(
                "Could not read mode status for chat %s "
                "before morning send: %s", chat_id, e,
            )
    in_other_mode = bool(
        is_auto and status and status != TRADUZIONE_STATUS)
    if content.word_message:
        try:
            last = storage_service.get_last_word_of_day(chat_id)
        except Exception:
            last = None
        if last and last[1] == today_str:
            logger.info(
                "Word of the day already sent today for chat %s; "
                "skipping stored word.", chat_id,
            )
        else:
            try:
                send_word_message(bot, chat_id, content.word_message)
                if content.word:
                    try:
                        storage_service.set_last_word_of_day(
                            content.word, today_str, chat_id,
                        )
                    except Exception as e:
                        logger.warning(
                            "Could not record word of the day for "
                            "chat %s: %s", chat_id, e,
                        )
            except Exception as e:
                logger.warning(
                    "Word of the day send failed for chat %s "
                    "(exercise still sent): %s", chat_id, e,
                )

    send_long_message(
        bot=bot, chat_id=chat_id,
        text=f"🌅 {content.exercise_text}",
    )

    # --- exercise delivered; everything below is best-effort ---
    try:
        storage_service.update_exercise(content.exercise_text, chat_id)
    except Exception as e:
        logger.error(
            "Could not store current exercise for chat %s: %s",
            chat_id, e,
        )

    # Idle/traduzione/manual: the exercise puts (or keeps)
    # the chat in traduzione mode (DB status, either
    # instance): typed text is the solution, reply buttons
    # are Nuovo esercizio / Traduco dopo. In another mode
    # the status and that mode's state (conversation
    # history, lesson attempt) are left exactly as they
    # are; only the Comincia traduzione tap switches, via
    # the same cleanup the Traduzione button performs.
    if is_auto and not in_other_mode:
        # Re-read: user may have entered lezioni/conversation
        # while the exercise was being generated/sent; never
        # overwrite that newer status.
        try:
            raw = storage_service.get_user_status(chat_id)
            now = raw.strip().upper() if isinstance(raw, str) else ""
            if now and now != TRADUZIONE_STATUS:
                in_other_mode = True
        except Exception:
            pass
    if not in_other_mode:
        try:
            storage_service.set_user_status(
                chat_id, TRADUZIONE_STATUS)
        except Exception as e:
            logger.warning(
                "Could not set traduzione status for chat %s: %s",
                chat_id, e,
            )

    try:
        save_last_run_date(storage_service, today_str, chat_id=chat_id)
    except Exception as e:
        logger.error(
            "Could not save last run date/streak for chat %s: %s",
            chat_id, e,
        )

    # Pinned card refreshed BEFORE the keyboard prompt, so
    # the traduzione keyboard is the last markup sent and
    # stays visible below the input. Best-effort throughout:
    # the exercise is already delivered.
    update_progress_card(bot, storage_service, chat_id)
    try:
        if in_other_mode:
            # Inline markup only: the other mode's reply
            # keyboard below the input stays as it is.
            bot.send_message(
                chat_id,
                "🌅 Ecco l'esercizio di oggi. Quando vuoi, "
                "tocca Comincia traduzione per iniziare.",
                reply_markup=comincia_traduzione_markup(),
            )
        else:
            bot.send_message(
                chat_id,
                "✍️ Rispondi con la tua soluzione e te la correggo. "
                "Nuovo esercizio lo scarta; Traduco dopo esce.",
                reply_markup=traduzione_keyboard(),
            )
    except Exception as e:
        logger.warning(
            "Traduzione keyboard send failed for chat %s: %s",
            chat_id, e,
        )


def _notify_empty_context(chat_id) -> None:
    try:
        bot.send_message(
            chat_id,
            "⚠️ Non riesco a generare l'esercizio: il "
            "contesto di apprendimento è vuoto. "
            "Riprova più tardi o scrivi 'context' "
            "per controllare.",
        )
    except Exception as tg_err:
        logger.error(
            "Failed to send empty-context notice: %s", tg_err,
        )


def _is_telegram_403(error) -> bool:
    """True for Telegram 403 (user blocked the bot): permanent,
    park the sent_daily row instead of burning retries."""
    code = getattr(error, "error_code", None)
    if code == 403:
        return True
    text = str(error).lower()
    return "403" in text and (
        "blocked" in text or "forbidden" in text
        or "deactivated" in text or "kicked" in text)


def _send_one_morning_user(
    chat_id, today_str: str, catch_up: bool,
    notify_failure: bool = True,
) -> str:
    """Morning send for one user; returns the outcome name.

    Serves the always-ready stored next exercise instantly
    (word of the day generated separately); falls back to
    synchronous generation when the slot is empty/failed --
    never an empty or silent reply. After a successful send
    the slot is cleared and the following exercise is queued
    asynchronously. Never raises.
    """
    if catch_up:
        try:
            if get_last_run_date(
                storage_service, chat_id=chat_id,
            ) == today_str:
                return "skipped_already_run"
        except Exception as e:
            logger.warning(
                "Could not read last run date for chat %s: %s",
                chat_id, e,
            )

    # Already sent today via the legacy table (transition).
    try:
        legacy = storage_service.get_pregenerated(chat_id, today_str)
    except Exception:
        legacy = None
    if legacy and str(legacy.get("status") or "").lower() == "sent":
        return "skipped_sent"

    content, source = _ready_stored_content(chat_id, today_str)
    generated_on_the_fly = False
    if content is not None:
        if not content.word_message:
            content.word, content.word_message = generate_word_of_day(
                chat_id, today_str=today_str,
            )
    else:
        try:
            content = generate_daily_content(
                chat_id,
                today_str=today_str,
                include_word=True,
            )
            generated_on_the_fly = True
        except EmptyLearningContextError:
            logger.warning(
                "Learning context for chat %s is empty; "
                "cannot generate exercise.", chat_id,
            )
            _notify_empty_context(chat_id)
            try:
                save_last_run_date(
                    storage_service, today_str, chat_id=chat_id,
                )
            except Exception as e:
                logger.error(
                    "Could not save last run date for chat %s: %s",
                    chat_id, e,
                )
            return "failed"
        except Exception as e:
            logger.error(
                "Morning fallback generation failed for chat %s: %s",
                chat_id, e,
            )
            _notify_morning_failure(chat_id)
            return "failed"

    try:
        send_daily_content(
            chat_id, content, today_str=today_str, is_auto=True,
        )
    except Exception as e:
        logger.error(
            "Morning send failed for chat %s: %s", chat_id, e,
        )
        if _is_telegram_403(e):
            return "failed_403"
        if notify_failure:
            _notify_morning_failure(chat_id)
        return "failed"

    _clear_consumed(chat_id, today_str, source)
    return "sent_fallback" if generated_on_the_fly else "sent_pregenerated"


def _mark_pregenerated_failed(chat_id, today_str, error) -> None:
    try:
        storage_service.mark_pregenerated_failed(
            chat_id, today_str, error=error,
        )
    except Exception as e:
        logger.warning(
            "Could not record morning failure for chat %s: %s",
            chat_id, e,
        )


def _notify_morning_failure(chat_id) -> None:
    try:
        bot.send_message(
            chat_id,
            "⚠️ Non sono riuscito a inviarti l'esercizio di "
            "oggi. Scrivi 'traduzione' per riprovare.",
        )
    except Exception as tg_err:
        logger.error(
            "Failed to send morning failure notice to chat %s: %s",
            chat_id, tg_err,
        )


def run_sent_daily_sweeper(
    now: datetime | None = None,
) -> dict:
    """30-minute sweeper (Oracle): claim + send eligible users.

    Replaces the 07:00 job and startup catch-up. Every
    instance runs it; sent_daily claims (migration 0014) are
    atomic, so two instances never send the same user. A row
    is eligible at/after MORNING_TIME when status is null (or
    a stale processing lease >15 min), last_sent_at is null
    or >23h old, and failed_count < 30. Attempted chats are
    excluded for the rest of this run (simple retry policy:
    next sweep, 30 min later, tries again). Success is judged
    on the exercise only -- the word of the day is best-effort
    and its failure never counts. On success last_sent_at is
    anchored to today's scheduled morning time, not the actual
    success time, so late retries never push tomorrow's send.
    Telegram 403 parks the row (failed_count=30) for manual
    check. Returns outcome counters; never raises.
    """
    now = now or datetime.now(settings.timezone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=settings.timezone)
    today_str = now.strftime("%Y-%m-%d")
    anchor = now.replace(
        hour=settings.morning_time[0],
        minute=settings.morning_time[1],
        second=0, microsecond=0,
    )
    stats = {
        "total": 0,
        "sent_pregenerated": 0,
        "sent_fallback": 0,
        "skipped_sent": 0,
        "skipped_already_run": 0,
        "skipped_before_morning": 0,
        "failed": 0,
        "failed_403": 0,
        "parked": 0,
        "chunks": 0,
        "list_error": None,
    }
    if now < anchor:
        stats["skipped_before_morning"] = 1
        return stats
    try:
        storage_service.ensure_sent_daily_rows()
    except Exception as e:
        stats["list_error"] = str(e)
        logger.critical(
            "Sent-daily sweeper cannot backfill claim rows "
            "(migration 0014 applied?): %s", e,
        )
        return stats
    attempted: set = set()
    claimed_by = socket.gethostname()
    while True:
        try:
            claim = storage_service.claim_sent_daily(
                exclude_chat_ids=attempted,
                now=now,
                claimed_by=claimed_by,
            )
        except Exception as e:
            stats["list_error"] = str(e)
            logger.critical(
                "Sent-daily claim failed (migration 0014 "
                "applied?): %s", e,
            )
            break
        if not claim:
            break
        chat_id = claim["chat_id"]
        attempted.add(chat_id)
        stats["total"] += 1
        # Notify only on the first failure of a streak: retries
        # every 30 min must not spam the user.
        outcome = _send_one_morning_user(
            chat_id, today_str, catch_up=False,
            notify_failure=(claim.get("failed_count", 0) == 0),
        )
        if outcome in ("sent_pregenerated", "sent_fallback",
                       "skipped_sent"):
            try:
                storage_service.mark_sent_daily_success(
                    chat_id, anchor,
                )
            except Exception as e:
                logger.critical(
                    "Exercise sent to chat %s but marking "
                    "sent_daily success failed (duplicate "
                    "possible next sweep): %s", chat_id, e,
                )
            stats[outcome] += 1
        elif outcome == "failed_403":
            try:
                storage_service.mark_sent_daily_failed(
                    chat_id, park=True,
                )
            except Exception as e:
                logger.error(
                    "Could not park sent_daily for chat %s: %s",
                    chat_id, e,
                )
            stats["failed_403"] += 1
            stats["parked"] += 1
            logger.warning(
                "Chat %s blocked the bot (403); sent_daily "
                "parked at failed_count=30 for manual check.",
                chat_id,
            )
        else:
            try:
                storage_service.mark_sent_daily_failed(chat_id)
            except Exception as e:
                logger.error(
                    "Could not record sent_daily failure for "
                    "chat %s: %s", chat_id, e,
                )
            stats["failed"] += 1
            if claim.get("failed_count", 0) + 1 >= 30:
                stats["parked"] += 1
                logger.warning(
                    "Chat %s reached 30 daily-send failures; "
                    "parked for manual check.", chat_id,
                )
    if stats["total"] or stats["list_error"]:
        logger.info(
            "Sent-daily sweep for %s finished: %s",
            today_str, stats,
        )
    return stats


def run_morning_send_all(
    catch_up: bool = False, now: datetime | None = None,
) -> dict:
    """Compatibility wrapper: the sweeper is the morning send."""
    return run_sent_daily_sweeper(now=now)


def _run_traduzione(chat_id) -> None:
    """Manual "traduzione": ready exercise, else fallback.

    Consumes the stored next exercise instantly when present;
    otherwise generates synchronously (new user, failed async
    generation) -- never empty/silent. Either way the
    following exercise is queued async after the send.
    """
    now = datetime.now(settings.timezone)
    today_str = now.strftime("%Y-%m-%d")
    content, source = _ready_stored_content(chat_id, today_str)
    if content is None:
        try:
            content = generate_daily_content(
                chat_id,
                today_str=today_str,
                include_word=False,
            )
        except EmptyLearningContextError:
            _notify_empty_context(chat_id)
            return
        except Exception as e:
            logger.error(
                "Traduzione fallback generation failed for chat %s: %s",
                chat_id, e,
            )
            try:
                bot.send_message(
                    chat_id,
                    "⚠️ Non sono riuscito a generare un nuovo "
                    "esercizio. Riprova tra poco con 'traduzione'.",
                )
            except Exception as tg_err:
                logger.error(
                    "Failed to send traduzione failure notice: %s", tg_err,
                )
            return
    # Manual run: no word of the day.
    content.word = None
    content.word_message = None
    try:
        send_daily_content(
            chat_id, content, today_str=today_str, is_auto=False,
        )
    except Exception as e:
        logger.error("Traduzione send failed for chat %s: %s", chat_id, e)
        try:
            bot.send_message(
                chat_id,
                "⚠️ Non sono riuscito a inviarti l'esercizio. "
                "Riprova tra poco con 'traduzione'.",
            )
        except Exception:
            pass
        return
    _clear_consumed(chat_id, today_str, source)


def run_morning_task(chat_id: int | str | None = None, is_auto: bool = True):
    """Daily morning exercise entry point.

    - Automatic, no chat_id: the sent_daily sweeper claims and
      sends every eligible user. Returns the send stats.
    - Manual "traduzione" (explicit chat_id, is_auto=False): serve
      the stored next exercise (fallback: synchronous
      generation) and queue the following one.
    """
    if is_auto and chat_id is None:
        return run_morning_send_all()
    if is_auto:
        now = datetime.now(settings.timezone)
        _send_one_morning_user(
            chat_id, now.strftime("%Y-%m-%d"),
            catch_up=False,
        )
        return None
    _run_traduzione(chat_id)
    return None


def run_word_pool_job(now: datetime | None = None) -> bool:
    """Midnight job: generate today's shared pool words.

    Five sampled words per available context level, shuffled,
    explained in one batch Gemini call for every user; each
    user's index walks the pool during the day. Failure
    is logged inside ensure_word_pool and the morning/manual
    paths fall back to single-word generation -- never silent,
    never blocking the exercise.
    """
    now = now or datetime.now(settings.timezone)
    return ensure_word_pool(
        storage_service, gemini_service,
        now.strftime("%Y-%m-%d"),
    )


def run_processed_updates_cleanup() -> int:
    """Daily job: delete webhook dedupe rows older than 7 days.

    Telegram retries deliveries for hours, not days, so a week
    of update_ids is far more than dedupe needs. Best-effort:
    failure is logged and retried tomorrow; rows piling up for
    a day is harmless.
    """
    try:
        deleted = storage_service.cleanup_processed_updates(days=7)
    except Exception:
        logger.exception(
            "processed_updates cleanup failed; will retry tomorrow."
        )
        return 0
    if deleted:
        logger.info(
            "processed_updates cleanup deleted %s row(s) older "
            "than 7 days.", deleted,
        )
    return deleted


def schedule_daily_jobs(scheduler) -> None:
    """Registers midnight word pool + sent_daily sweeper.

    The sweeper runs every 30 minutes on every instance;
    atomic sent_daily claims prevent duplicates. It only
    sends at/after MORNING_TIME to eligible rows, so the 48
    daily runs are one cheap claim query when nobody is due.
    max_instances/coalesce keep a slow run from overlapping
    itself in this process.
    """
    tz_name = getattr(settings.timezone, "key", str(settings.timezone))
    scheduler.add_job(
        run_word_pool_job, "cron",
        hour=0, minute=0,
        id="word_pool_midnight", replace_existing=True,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        run_processed_updates_cleanup, "cron",
        hour=3, minute=30,
        id="processed_updates_cleanup", replace_existing=True,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        run_sent_daily_sweeper, "interval",
        minutes=30,
        id="sent_daily_sweeper", replace_existing=True,
        max_instances=1, coalesce=True,
    )
    logger.info(
        "Daily jobs scheduled: word pool at 00:00, "
        "sent_daily sweeper every 30 min (sends from %s %s).",
        format_time_of_day(settings.morning_time), tz_name,
    )


def dispatch_webhook_update(update: dict) -> None:
    """Hands one webhook update to the normal TeleBot dispatch.

    Runs in a daemon thread so the HTTP response to Telegram is
    immediate; the registered handlers (access check, commands,
    conversation mode, correction flow) are transport-agnostic
    and see no difference from any other delivery mechanism.

    Exception: the temporary /logs command is handled here, in
    its own thread, before TeleBot's handler pool — a stuck
    handler (Gemini/DB) must not block the very command used to
    debug it. The webhook secret has already been validated by
    TelegramWebhook.handle. Only DB admins (role value >= 9999)
    may use it; denial is silent and fail-closed.
    """
    message = update.get("message") or {} if isinstance(update, dict) else {}
    if parse_logs_command(message.get("text")) is not None:
        def _logs() -> None:
            try:
                try_handle_admin_update(
                    bot,
                    update,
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
                    role_value_provider=(
                        storage_service.get_user_role_value
                    ),
                )
            except Exception:
                logger.exception("Failed handling /logs update.")

        threading.Thread(target=_logs, daemon=True).start()
        return

    def _process() -> None:
        try:
            bot.process_new_updates([Update.de_json(json.dumps(update))])
        except Exception:
            logger.exception(
                "Failed processing webhook update %s.", update.get("update_id")
            )

    threading.Thread(target=_process, daemon=True).start()


def main() -> None:
    """Bootstraps services, registers handlers, and starts scheduler and updates."""
    logger.info("Starting German Learning Bot...")

    # Register message routes first, so no webhook delivery can
    # arrive before the handlers exist.
    register_handlers(
        bot=bot,
        storage=storage_service,
        access=access_service,
        gemini=gemini_service,
        trigger_morning_task_fn=run_morning_task,
        on_correction_done=ensure_next_exercise_async,
    )

    # Italian command menu + menu button, with the /logs entry
    # scoped to admin chats only. Best-effort in a thread: a slow
    # or failing Telegram API must not delay webhook/scheduler
    # startup, and the bot works without the menu.
    def _setup_command_menu() -> None:
        try:
            admin_ids = storage_service.list_admin_chat_ids()
        except Exception as e:
            logger.warning(
                "Could not list admin chats for command menu: %s", e,
            )
            admin_ids = []
        setup_bot_commands(bot, admin_chat_ids=admin_ids)

    threading.Thread(target=_setup_command_menu, daemon=True).start()

    # Update delivery is webhook-only: there is no polling mode
    # and no fallback. The webhook is registered with Telegram
    # once (services/telegram_webhook.py CLI); registration
    # persists across restarts/deploys.
    if not settings.telegram_webhook_secret:
        # Fail closed, but stay up: the endpoint answers 503 to
        # every delivery (Telegram retries), while the website,
        # /healthz and the morning-exercise scheduler keep
        # working. Fix TELEGRAM_WEBHOOK_SECRET in the server
        # environment and restart. Never accept updates without
        # the secret, and never fall back to polling.
        logger.critical(
            "TELEGRAM_WEBHOOK_SECRET is not set: the webhook "
            "endpoint will reject all updates with 503 until it "
            "is configured and the bot is restarted."
        )
    # Dedupe: update_ids are inserted into processed_updates
    # before processing, so a Telegram retry landing on the
    # other instance is dropped too (in-memory guard in front
    # for same-instance retries; DB failure falls back to
    # in-memory only, logged critically).
    webhook = TelegramWebhook(
        secret=settings.telegram_webhook_secret,
        dispatch=dispatch_webhook_update,
        guard=DatabaseDuplicateGuard(
            storage_service.record_update_if_new
        ),
        # Per-chat bucket limiter after dedupe, before dispatch:
        # double-tap traduzione / stuck clients are silently dropped
        # (logged), callbacks get their own generous bucket.
        rate_limiter=PerChatRateLimiter(
            burst=settings.rate_limit_burst,
            refill_seconds=settings.rate_limit_refill_seconds,
            callback_burst=settings.rate_limit_callback_burst,
            callback_refill_seconds=(
                settings.rate_limit_callback_refill_seconds
            ),
        ),
    )

    # Serve the landing page (services/website/index.html) and
    # POST /telegram/webhook from this process, in a daemon
    # thread. The server always runs — it is the only way
    # updates arrive. A bind failure is logged critically and
    # never crashes the bot: the scheduler keeps running and
    # Telegram retries deliveries until the port problem is
    # fixed and the bot restarted.
    # Website payments (Telegram Login + Stripe) mount on the
    # same server; unconfigured = 503 endpoints, fail closed.
    # The bot itself never mentions payment.
    web_payments = WebPayments(
        WebPaymentsConfig.from_settings(settings), storage_service)
    website_server = start_website_server(
        port=settings.website_port,
        webhook=webhook,
        payments=web_payments,
    )
    if website_server is None:
        logger.critical(
            "HTTP server failed to start on port %s: no Telegram "
            "updates can arrive until this is fixed and the bot "
            "is restarted.",
            settings.website_port,
        )

    now = datetime.now(settings.timezone)
    today = now.strftime("%Y-%m-%d")
    try:
        last_run = get_last_run_date(
            storage_service, chat_id=settings.telegram_chat_id or None
        )
    except Exception:
        # Configured-but-unreachable DB must not prevent the
        # webhook/website from starting; errors surface here and
        # on each use, and the sweeper retries every 30 min.
        logger.exception(
            "Could not read last run date at startup; continuing. "
            "Check Oracle configuration / DB availability."
        )
        last_run = today

    logger.info("Last recorded run: %s (Today: %s)", last_run, today)

    # Startup: one sweeper pass immediately (it sends only
    # eligible rows at/after MORNING_TIME, so a restart at any
    # hour is safe and duplicates impossible).
    threading.Thread(
        target=run_sent_daily_sweeper, daemon=True,
        name="sent-daily-startup",
    ).start()

    # Daily jobs: midnight word pool + sent_daily sweeper
    # every 30 min. MORNING_TIME / TIMEZONE env; next
    # exercises are generated
    # async after replies/consumption, not at 04:00.
    scheduler = BackgroundScheduler(timezone=settings.timezone)
    schedule_daily_jobs(scheduler)
    scheduler.start()
    logger.info("Scheduler started.")

    # Startup catch-up for the word pool: a restart/deploy
    # after midnight must not leave today pool-less until the
    # first ask generates it synchronously. Async + idempotent
    # (no-op when today's 20 words already exist).
    threading.Thread(
        target=run_word_pool_job, daemon=True,
        name="word-pool-startup",
    ).start()

    try:
        logger.info(
            "Bot listening for Telegram updates via webhook "
            "(POST /telegram/webhook on port %s)...",
            settings.website_port,
        )
        # Updates arrive on the HTTP server thread; the main
        # thread just waits for shutdown.
        threading.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down bot...")
        stop_website_server(website_server)
        scheduler.shutdown()


if __name__ == "__main__":
    main()
