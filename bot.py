"""
Main entry point for the German Learning Telegram Bot.
"""
import json
import time
import threading
import logging
from datetime import datetime
from telebot import TeleBot
from telebot.types import Update
from apscheduler.schedulers.background import BackgroundScheduler

from config import settings, logger
from state import get_last_run_date, save_last_run_date
from prompts import Prompts
from services import (
    GeminiService,
    create_default_access_service,
    create_default_payment_service,
    create_default_storage,
)
from handlers import register_handlers, send_long_message, send_payment_request
from handlers.conversation import exit_conversation_for_daily_exercise
from services.website import start_website_server, stop_website_server
from services.telegram_webhook import TelegramWebhook
from services.admin_logs import parse_logs_command, try_handle_admin_update
from services.word_of_day import send_word_of_day

# Service instances
# Storage goes through the StorageService interface: Oracle
# Autonomous Database by default (STORAGE_BACKEND=oracle,
# multi-user), Google Sheets with STORAGE_BACKEND=sheets (the
# rollback). If Oracle is selected but not configured on the
# server, create_default_storage logs critically and falls back
# to Sheets so a deploy cannot take the bot down. The access
# service follows the actual storage: DB tiers with Oracle,
# everyone-free with Sheets. Both share one connection pool.
storage_service = create_default_storage()
access_service = create_default_access_service(storage_service)
# Payment goes through the PaymentService interface; by default this
# is the fake implementation (a fake checkout link, no real money).
# Stripe is opt-in only — see services/payment.py — because the
# server cannot handle Stripe webhooks yet.
payment_service = create_default_payment_service()
gemini_service = GeminiService()
bot = TeleBot(settings.telegram_token)


def run_morning_task(chat_id: int | str | None = None, is_auto: bool = True) -> None:
    """Executes the daily morning exercise generator with retry logic.

    NOTE: the automatic run still targets the single configured
    chat (TELEGRAM_CHAT_ID) / the chat that typed "ancora".
    Per-user morning fan-out over all registered users is the
    next step; storage is already per chat.
    """
    target_chat_id = chat_id if chat_id is not None else settings.telegram_chat_id
    max_retries = settings.morning_task_max_retries
    retry_delay = settings.morning_task_retry_delay_seconds

    for attempt in range(1, max_retries + 1):
        try:
            logger.info("Starting morning task (Attempt %d/%d)...", attempt, max_retries)

            # 1. Fetch learning context for this chat (Oracle:
            # common level word list + personal word-list blob;
            # Sheets: A10)
            context_text = storage_service.get_context(target_chat_id)
            today_str = datetime.now(settings.timezone).strftime("%Y-%m-%d")

            if not context_text:
                # Never fail silently: an empty context used to
                # swallow "ancora" with no reply at all
                # (2026-12-14). Tell the user, log a warning, and
                # for a manual "ancora" do not mark today as done,
                # so fixing the context and retrying works. The
                # automatic run marks today done after notifying,
                # to avoid repeating the alert on every restart
                # catch-up. (Oracle get_context already falls back
                # to a built-in word list, so this mainly guards
                # the Sheets backend.)
                logger.warning(
                    "Learning context for chat %s is empty; "
                    "cannot generate exercise.", target_chat_id,
                )
                try:
                    bot.send_message(
                        target_chat_id,
                        "⚠️ Non riesco a generare l'esercizio: il "
                        "contesto di apprendimento è vuoto. "
                        "Riprova più tardi o scrivi 'context' "
                        "per controllare.",
                    )
                except Exception as tg_err:
                    logger.error(
                        "Failed to send empty-context notice: %s",
                        tg_err,
                    )
                if is_auto:
                    save_last_run_date(
                        storage_service, today_str,
                        chat_id=target_chat_id,
                    )
                return

            # 2. Build dynamic prompt (Friday includes summary update instructions).
            # The prompt is framed as certificate-exam preparation
            # for the user's level from the DB (users.level_code,
            # fallback A1; Sheets uses DEFAULT_LEVEL). The teacher sentence
            # is added at prompt assembly, never stored in the
            # word-list context.
            try:
                level = storage_service.get_user_level(target_chat_id)
            except Exception as e:
                logger.warning(
                    "Could not read user level for chat %s: %s",
                    target_chat_id, e,
                )
                level = None
            now = datetime.now(settings.timezone)
            is_friday = (now.weekday() == 4) and is_auto
            prompt = Prompts.daily_exercise(
                context=context_text, is_friday=is_friday, level=level,
            )

            # 3. Call Gemini
            gemini_reply = gemini_service.generate_content(prompt)

            # 3b. Word of the day: automatic morning run only,
            # right before the exercise message. Generated after
            # the exercise so a Gemini failure above cannot leave
            # a word with no exercise; its own failure never
            # blocks the exercise (send_word_of_day never raises
            # and skips if already sent today, e.g. on retry).
            if is_auto:
                send_word_of_day(
                    bot=bot,
                    chat_id=target_chat_id,
                    storage=storage_service,
                    gemini=gemini_service,
                    level=level,
                    today_str=today_str,
                )

            # 4. Handle summary marker
            exercise_sent = False
            if Prompts.MARKER_SUMMARY in gemini_reply:
                parts = gemini_reply.split(Prompts.MARKER_SUMMARY, 1)
                telegram_exercise = parts[0].strip()
                new_context = parts[1].strip()

                # Update context (Oracle: append to the user's
                # personal word-list blob; Sheets: append below
                # A10)
                storage_service.update_context(new_context, target_chat_id)
                logger.info("New learning context saved for chat %s.", target_chat_id)

                # Send exercise to Telegram and store it
                if telegram_exercise:
                    msg = f"🌅{telegram_exercise}"
                    send_long_message(bot=bot, chat_id=target_chat_id, text=msg)
                    storage_service.update_exercise(
                        telegram_exercise, target_chat_id
                    )
                    exercise_sent = True
            else:
                # Normal exercise flow
                msg = f"🌅 {gemini_reply}"
                send_long_message(bot=bot, chat_id=target_chat_id, text=msg)
                storage_service.update_exercise(gemini_reply, target_chat_id)
                exercise_sent = True

            # 5. After the daily exercise, ask free chats to subscribe
            # (EUR 5/month). Only for the automatic morning run — a
            # manual "ancora" run does not repeat the request — and
            # only when an exercise was actually sent. A payment
            # failure never fails the morning task: it is logged
            # inside send_payment_request and the run still completes.
            # Sending the automatic daily exercise ends any
            # conversation in progress (a manual "ancora" run does
            # not — and in conversation mode "ancora" is treated as
            # a conversation reply anyway).
            if is_auto and exercise_sent:
                exit_conversation_for_daily_exercise(storage_service, target_chat_id)

            if is_auto and exercise_sent:
                send_payment_request(
                    bot=bot,
                    chat_id=target_chat_id,
                    access=access_service,
                    payment=payment_service,
                )

            # Mark today as completed
            save_last_run_date(
                storage_service, today_str, chat_id=target_chat_id
            )
            logger.info("Morning task completed successfully.")
            return

        except Exception as e:
            err_msg = str(e)
            logger.error("Morning task attempt %d failed: %s", attempt, err_msg)

            if attempt < max_retries:
                logger.info("Retrying in %d seconds...", retry_delay)
                time.sleep(retry_delay)
            else:
                logger.critical("All %d morning task attempts failed. Sending alert to Telegram.", max_retries)
                try:
                    alert_msg = (
                        f"❌ **ERRORE CRITICO Task Mattutino**\n\n"
                        f"Il task delle 8:00 è fallito dopo {max_retries} tentativi consecutivi.\n\n"
                        f"**Errore:**\n`{err_msg}`"
                    )
                    bot.send_message(target_chat_id, alert_msg)
                except Exception as tg_err:
                    logger.error("Failed to send error notification on Telegram: %s", tg_err)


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
                        settings.gen_api_key,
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
    )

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
    webhook = TelegramWebhook(
        secret=settings.telegram_webhook_secret,
        dispatch=dispatch_webhook_update,
    )

    # Serve the landing page (services/website/index.html) and
    # POST /telegram/webhook from this process, in a daemon
    # thread. The server always runs — it is the only way
    # updates arrive. A bind failure is logged critically and
    # never crashes the bot: the scheduler keeps running and
    # Telegram retries deliveries until the port problem is
    # fixed and the bot restarted.
    website_server = start_website_server(
        port=settings.website_port,
        webhook=webhook,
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
        # Configured-but-unreachable storage must not prevent the
        # webhook/website from starting; errors surface here and
        # on each use, rollback is STORAGE_BACKEND=sheets.
        logger.exception(
            "Could not read last run date at startup; continuing. "
            "Check storage configuration (rollback: "
            "STORAGE_BACKEND=sheets and restart)."
        )
        last_run = today

    logger.info("Last recorded run: %s (Today: %s)", last_run, today)

    # Catch-up check: If today's run was missed and it is already 8:00 or later
    if last_run != today:
        if now.hour >= 8:
            logger.info("8:00 AM has already passed today and task was not executed. Triggering immediate run...")
            threading.Thread(target=run_morning_task, daemon=True).start()
        else:
            logger.info("Task not yet executed today, but current time is before 8:00 AM. Scheduler will trigger.")

    # Schedule daily morning task at 07:00 (Europe/Rome timezone)
    scheduler = BackgroundScheduler(timezone=settings.timezone)
    scheduler.add_job(run_morning_task, "cron", hour=7, minute=0)
    scheduler.start()
    logger.info("Scheduler started. Daily task set for 07:00 Europe/Rome.")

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
