"""
Main entry point for the German Learning Telegram Bot.
"""
import time
import threading
import logging
from datetime import datetime
from telebot import TeleBot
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
from services.website import start_website_server, stop_website_server

# Service instances
# Storage goes through the StorageService interface; by default this
# is Google Sheets. Swap the backend in create_default_storage().
storage_service = create_default_storage()
access_service = create_default_access_service()
# Payment goes through the PaymentService interface; by default this
# is the fake implementation (a fake checkout link, no real money).
# Stripe is opt-in only — see services/payment.py — because the
# server cannot handle Stripe webhooks yet.
payment_service = create_default_payment_service()
gemini_service = GeminiService()
bot = TeleBot(settings.telegram_token)


def run_morning_task(chat_id: int | str | None = None, is_auto: bool = True) -> None:
    """Executes the daily morning exercise generator with retry logic."""
    target_chat_id = chat_id if chat_id is not None else settings.telegram_chat_id
    max_retries = settings.morning_task_max_retries
    retry_delay = settings.morning_task_retry_delay_seconds

    for attempt in range(1, max_retries + 1):
        try:
            logger.info("Starting morning task (Attempt %d/%d)...", attempt, max_retries)

            # 1. Fetch learning context from cell A10
            context_text = storage_service.get_context()
            today_str = datetime.now(settings.timezone).strftime("%Y-%m-%d")

            if not context_text:
                logger.info("Context cell %s is empty. Task completed without sending.", settings.cell_context)
                save_last_run_date(storage_service, today_str)
                return

            # 2. Build dynamic prompt (Friday includes summary update instructions)
            now = datetime.now(settings.timezone)
            is_friday = (now.weekday() == 4) and is_auto
            prompt = Prompts.daily_exercise(context=context_text, is_friday=is_friday)

            # 3. Call Gemini
            gemini_reply = gemini_service.generate_content(prompt)

            # 4. Handle summary marker
            exercise_sent = False
            if Prompts.MARKER_SUMMARY in gemini_reply:
                parts = gemini_reply.split(Prompts.MARKER_SUMMARY, 1)
                telegram_exercise = parts[0].strip()
                new_context = parts[1].strip()

                # Update context in cell A10
                storage_service.update_context(new_context)
                logger.info("New learning context successfully saved to %s.", settings.cell_context)

                # Send exercise to Telegram and save to cell Z10
                if telegram_exercise:
                    msg = f"🌅{telegram_exercise}"
                    send_long_message(bot=bot, chat_id=target_chat_id, text=msg)
                    storage_service.update_exercise(telegram_exercise)
                    exercise_sent = True
            else:
                # Normal exercise flow
                msg = f"🌅 {gemini_reply}"
                send_long_message(bot=bot, chat_id=target_chat_id, text=msg)
                storage_service.update_exercise(gemini_reply)
                exercise_sent = True

            # 5. After the daily exercise, ask free chats to subscribe
            # (EUR 5/month). Only for the automatic morning run — a
            # manual "ancora" run does not repeat the request — and
            # only when an exercise was actually sent. A payment
            # failure never fails the morning task: it is logged
            # inside send_payment_request and the run still completes.
            if is_auto and exercise_sent:
                send_payment_request(
                    bot=bot,
                    chat_id=target_chat_id,
                    access=access_service,
                    payment=payment_service,
                )

            # Mark today as completed
            save_last_run_date(storage_service, today_str)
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


def main() -> None:
    """Bootstraps services, registers handlers, and starts scheduler and polling."""
    logger.info("Starting German Learning Bot...")

    # Serve the landing page (services/website/index.html) from this
    # process, in a daemon thread. A bind failure is logged and
    # never crashes the bot; WEBSITE_ENABLED=false disables it.
    website_server = start_website_server(
        enabled=settings.website_enabled,
        port=settings.website_port,
    )

    # Register message routes
    register_handlers(
        bot=bot,
        storage=storage_service,
        access=access_service,
        gemini=gemini_service,
        trigger_morning_task_fn=run_morning_task,
    )

    now = datetime.now(settings.timezone)
    today = now.strftime("%Y-%m-%d")
    last_run = get_last_run_date(storage_service)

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

    logger.info("Bot listening for Telegram messages (Long Polling)...")
    try:
        bot.infinity_polling()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down bot...")
        stop_website_server(website_server)
        scheduler.shutdown()


if __name__ == "__main__":
    main()
