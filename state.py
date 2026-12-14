"""
Streak and daily-run logic, on top of the storage service.

The streak and the last daily-run date are read and written
through the ``StorageService`` interface (Oracle users row by
default; Google Sheets cells E10/F10 on the rollback backend),
per chat where the backend supports it.

Only the *rules* live here: how a recorded date changes the streak.
"""
import logging
from datetime import datetime

from services.storage import StorageService

logger = logging.getLogger(__name__)


def _call(fn, *args, chat_id=None):
    """Calls a storage method, passing chat_id only when known.

    Keeps older storage implementations/fakes that do not accept
    a chat_id working for the no-chat (single-learner) calls.
    """
    if chat_id is None:
        return fn(*args)
    return fn(*args, chat_id=chat_id)


def get_last_run_date(storage: StorageService, chat_id=None) -> str | None:
    """Reads the last daily exercise run date (YYYY-MM-DD), if any."""
    return _call(storage.get_last_run_date, chat_id=chat_id)


def get_streak(storage: StorageService, chat_id=None) -> tuple[int, int]:
    """Returns (current_streak, max_streak) from storage."""
    return _call(storage.get_streak, chat_id=chat_id)


def save_last_run_date(storage: StorageService, date_str: str, chat_id=None) -> None:
    """Records a daily exercise run on ``date_str`` and updates the streak.

    Streak rules (unchanged from the file-based version):
    consecutive day extends the streak, same day keeps it, a gap
    of more than one day resets it to 1, and the first ever run
    starts it at 1.
    """
    old_date_str = _call(storage.get_last_run_date, chat_id=chat_id)
    old_streak, max_streak = _call(storage.get_streak, chat_id=chat_id)

    if old_date_str:
        try:
            old_date = datetime.strptime(old_date_str, "%Y-%m-%d").date()
            new_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            diff = (new_date - old_date).days

            if diff == 1:
                new_streak = old_streak + 1
            elif diff == 0:
                new_streak = old_streak
            else:
                new_streak = 1
        except ValueError:
            new_streak = 1
    else:
        new_streak = 1

    new_max = max(max_streak, new_streak)

    _call(storage.update_last_run_date, date_str, chat_id=chat_id)
    _call(storage.update_streak, new_streak, new_max, chat_id=chat_id)
    logger.info("Saved state: date=%s, streak=%d, max_streak=%d", date_str, new_streak, new_max)


def format_streak_message(streak: int, max_streak: int) -> str:
    """Formats a motivational streak message."""
    if streak == 0:
        return ""

    # Milestone messages
    if streak >= 100:
        fire = "🔥" * 5
        msg = f"\n\n{fire} STREAK: {streak} GIORNI! {fire}\nSei una leggenda! Record: {max_streak}"
    elif streak >= 30:
        msg = f"\n\n🔥🔥🔥 Streak: {streak} giorni! Incredibile! Record: {max_streak}"
    elif streak >= 7:
        msg = f"\n\n🔥🔥 Streak: {streak} giorni di fila! Record: {max_streak}"
    elif streak > 1:
        msg = f"\n\n🔥 Streak: {streak} giorni di fila!"
    else:
        msg = "\n\n💪 Primo giorno! Inizia la streak!"

    return msg
