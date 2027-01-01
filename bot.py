"""
Main entry point for the German Learning Telegram Bot.
"""
import json
import random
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
    ensure_word_queue,
    generate_word_message,
    send_word_message,
    take_queue_word,
)
from services.exercise_format import (
    is_valid_exercise_payload,
    parse_exercise_payload,
    parse_stored_exercise,
    send_exercise,
    serialize_exercise_payload,
)
from services.exercise_themes import random_theme, theme_for_date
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


@dataclass
class DailyContent:
    """One user's daily word + exercise, generated or stored.

    ``exercise_text`` is the clean Italian text; German help
    lives in ``glossary``.  ``stored_text`` is the canonical
    JSON written to the existing exercise_text CLOB columns.
    """

    exercise_text: str
    glossary: list | None = None
    word: str | None = None
    word_message: str | None = None
    level: str | None = None

    @property
    def exercise_payload(self) -> dict:
        return {
            "italian_text": self.exercise_text,
            "glossary": self.glossary or [],
        }

    @property
    def stored_text(self) -> str:
        return serialize_exercise_payload(self.exercise_payload)


def _lesson_titles(chat_id, level) -> list[str]:
    """Lesson titles of the user's level: topics covered.

    DB first (list_lesson_chapters), seed file fallback so a
    lessons outage never blocks the exercise. Placeholder
    chapters are dropped.
    """
    lvl = Prompts.normalise_level(level)
    try:
        chapters = storage_service.list_lesson_chapters(chat_id, lvl)
        titles = [str(c.get("title_it") or "").strip()
                  for c in chapters or []]
        titles = [t for t in titles
                  if t and "placeholder" not in t.lower()]
        if titles:
            return titles
    except Exception as e:
        logger.warning(
            "Could not read lesson titles for chat %s: %s",
            chat_id, e,
        )
    try:
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            seed = json.load(fh)
        chapters = seed["levels"][lvl]["chapters"]
        return [c["title_it"] for c in chapters
                if "placeholder" not in c["title_it"].lower()]
    except Exception as e:
        logger.warning("Lesson seed titles unavailable: %s", e)
        return []


def _select_focus_lesson_titles(
    lesson_titles, rng: random.Random | None = None,
) -> list[str]:
    """Pick up to two distinct lesson titles as exercise focus.

    A fresh random draw for every generated exercise gives
    each text a strong review target without storing daily
    state or changing the per-user pre-generation flow.
    """
    titles = list(dict.fromkeys(
        str(t).strip() for t in (lesson_titles or [])
        if str(t).strip()
    ))
    if len(titles) <= 2:
        return titles
    return (rng or random).sample(titles, 2)


def generate_daily_content(
    chat_id,
    *,
    today_str: str,
    include_word: bool,
    on_demand: bool = False,
) -> DailyContent:
    """Generates one user's daily exercise (+ word of the day).

    Generation only -- nothing is sent and no context is
    updated here, so the same code serves async next-exercise
    generation (store the result) and the synchronous
    fallback at send time. Raises whatever
    Gemini raises on failure; a word-of-the-day failure never
    blocks the exercise (the content simply has no word).
    """
    # Redesign (Federico, 2026-12-29): no word-list
    # constraint -- sampled mandatory words produced word
    # salad. The prompt gets the lesson titles of the
    # user's level (topics covered, from DB, seed fallback)
    # and one theme: deterministic daily rotation for the
    # morning exercise, random on demand so repeated taps
    # vary. Two lesson titles are drawn at random for each
    # generation as the strong-review focus; all titles
    # remain available as supporting context.
    try:
        level = storage_service.get_user_level(chat_id)
    except Exception as e:
        logger.warning(
            "Could not read user level for chat %s: %s", chat_id, e,
        )
        level = None
    lesson_titles = _lesson_titles(chat_id, level)
    focus_lesson_titles = _select_focus_lesson_titles(lesson_titles)
    theme = random_theme() if on_demand else theme_for_date(today_str)
    logger.info(
        "Exercise prompt for chat %s: level %s, %d lesson "
        "titles, focus %r, theme %r.",
        chat_id, level, len(lesson_titles),
        focus_lesson_titles, theme,
    )

    # Structured JSON reply, validated: a clearly German,
    # empty/unparseable, or sparsely glossed payload is
    # retried once with an explicit correction note and the
    # same theme/titles; a second failure raises, so callers
    # notify / record the failure instead of sending a German
    # "exercise" or one whose separate glossary misses most
    # nouns, verbs and adjectives.  A legacy inline-gloss
    # reply is converted deterministically by the parser.
    exercise_payload = None
    retry_note = ""
    for attempt in (1, 2):
        prompt = Prompts.daily_exercise(
            lesson_titles=lesson_titles,
            focus_lesson_titles=focus_lesson_titles,
            theme=theme, level=level, retry_note=retry_note,
        )
        gemini_reply = gemini_service.generate_content(prompt)
        candidate = parse_exercise_payload(
            str(gemini_reply or "").partition(
                "--- ECCO IL RIASSUNTO ---")[0])
        if is_valid_exercise_payload(candidate):
            exercise_payload = candidate
            break
        if candidate and candidate.get("italian_text"):
            reason = "German text or too few glossary entries"
            retry_note = (
                "Il tentativo precedente non era valido: il "
                "testo era in tedesco oppure il glossario "
                "separato era quasi vuoto. Riscrivi il testo "
                "pulito IN ITALIANO, senza tedesco e senza "
                "parentesi, e compila il campo glossary con "
                "OGNI sostantivo (articolo + nominativo "
                "singolare), OGNI verbo (infinito) e OGNI "
                "aggettivo (forma base) distinto, senza "
                "limite di numero. Rispondi solo con il JSON "
                "richiesto."
            )
        else:
            reason = "empty or unparseable reply"
            retry_note = (
                "Il tentativo precedente non era valido: la "
                "risposta era vuota o non era il JSON "
                "richiesto. Scrivi il testo pulito IN "
                "ITALIANO, senza parentesi, con il glossario "
                "separato completo, e rispondi solo con il "
                "JSON richiesto."
            )
        logger.warning(
            "Exercise attempt %d for chat %s rejected "
            "(%s): %.120r",
            attempt, chat_id, reason,
            (candidate or {}).get("italian_text", ""),
        )
    if not exercise_payload:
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
        exercise_text=exercise_payload["italian_text"],
        glossary=exercise_payload.get("glossary") or [],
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
    pooled = take_queue_word(storage_service, gemini_service)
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
            on_demand=True,
        )
        storage_service.save_next_exercise(
            chat_id, content.stored_text,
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
    if row and str(row.get("status") or "").lower() == "ready":
        payload = parse_stored_exercise(row.get("exercise_text"))
        if payload:
            return DailyContent(
                exercise_text=payload["italian_text"],
                glossary=payload.get("glossary") or [],
                level=level,
            ), "next"
    try:
        row = storage_service.get_pregenerated(chat_id, today_str)
    except Exception:
        row = None
    if row and str(row.get("status") or "").lower() == "ready":
        payload = parse_stored_exercise(row.get("exercise_text"))
        if payload:
            return DailyContent(
                exercise_text=payload["italian_text"],
                glossary=payload.get("glossary") or [],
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

    # One message only (Federico, 2026-12-24): clean
    # exercise text, expandable vocabulary table, short
    # German sign-off, and the keyboard attached here
    # instead of a separate prompt message.  Rich first;
    # definite rich rejection falls back to the same clean
    # text + plain vocabulary list in one message.  In
    # another mode the inline Comincia traduzione button
    # rides on the exercise; otherwise traduzione keyboard.
    send_exercise(
        bot,
        chat_id,
        content.exercise_payload,
        reply_markup=(
            comincia_traduzione_markup() if in_other_mode
            else traduzione_keyboard()),
    )

    # --- exercise delivered; everything below is best-effort ---
    try:
        storage_service.update_exercise(content.stored_text, chat_id)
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

    # Pinned card refresh; reply keyboard attached to the
    # exercise message persists across it. Best-effort:
    # the exercise is already delivered.
    update_progress_card(bot, storage_service, chat_id)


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
                on_demand=True,
            )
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


def run_word_queue_job() -> bool:
    """Startup queue check: bootstrap/refill if needed.

    The queue refills itself from serving traffic at 20
    remaining; this startup pass covers bootstrap (empty
    queue) and a restart while refill was due. Failure is
    logged inside ensure_word_queue; serving degrades to
    reservoir repeats, never to per-request generation.
    """
    return ensure_word_queue(storage_service, gemini_service)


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
    """Registers processed-updates cleanup + sent_daily sweeper.

    The sweeper runs at minutes 0 and 30 of every hour on
    every instance (cron trigger, so deploy/restart time
    cannot shift its phase and delay the 07:00 send);
    atomic sent_daily claims prevent duplicates. It only
    sends at/after MORNING_TIME to eligible rows, so the 48
    daily runs are one cheap claim query when nobody is due.
    max_instances/coalesce keep a slow run from overlapping
    itself in this process.
    """
    tz_name = getattr(settings.timezone, "key", str(settings.timezone))
    scheduler.add_job(
        run_processed_updates_cleanup, "cron",
        hour=3, minute=30,
        id="processed_updates_cleanup", replace_existing=True,
        max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        run_sent_daily_sweeper, "cron",
        minute="0,30",
        id="sent_daily_sweeper", replace_existing=True,
        max_instances=1, coalesce=True,
    )
    logger.info(
        "Daily jobs scheduled: sent_daily sweeper at "
        "minutes 0,30 (sends from %s %s).",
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

    # Daily jobs: sent_daily sweeper every 30 min.
    # MORNING_TIME / TIMEZONE env; next
    # exercises are generated
    # async after replies/consumption, not at 04:00.
    scheduler = BackgroundScheduler(timezone=settings.timezone)
    schedule_daily_jobs(scheduler)
    scheduler.start()
    logger.info("Scheduler started.")

    # Startup queue check: bootstrap an empty queue or refill
    # if due, async so startup never waits on Gemini. No-op
    # while more than 20 words remain.
    threading.Thread(
        target=run_word_queue_job, daemon=True,
        name="word-queue-startup",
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
