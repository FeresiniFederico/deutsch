"""
Google Sheets interaction service.

This is the rollback implementation of the storage interface
(``services.storage.StorageService``), selected with
``STORAGE_BACKEND=sheets``. The default backend is Oracle
(``services.oracle_storage.OracleStorage``, multi-user); Sheets
remains single-learner: every cell below is a global, so the
``chat_id`` parameters are accepted and ignored, and
``ensure_user`` / ``get_user_tier`` keep the interface defaults
(no registration, everyone free).
"""
import json
import logging
import gspread
from gspread.utils import a1_to_rowcol, rowcol_to_a1
from config import settings
from services.storage import StorageService, trim_conversation_history

logger = logging.getLogger(__name__)


class SheetsService(StorageService):
    def get_user_role_value(self, chat_id) -> int:
        """Sheets has no DB roles: 0, so /logs stays disabled."""
        return 0

    def get_user_level(self, chat_id=None) -> str:
        """No per-user level in Sheets: configurable DEFAULT_LEVEL.

        Normalised to a valid CEFR code (A1 fallback) so prompts
        never carry a bogus level; the level is not hardcoded.
        """
        from prompts.templates import Prompts
        return Prompts.normalise_level(settings.default_level)

    def __init__(self):
        self._client = None
        self._worksheet = None

    def _get_worksheet(self):
        """Lazy-loaded worksheet connection."""
        if self._worksheet is None:
            logger.info("Initializing gspread client with credentials: %s", settings.cred_file)
            self._client = gspread.service_account(filename=settings.cred_file)
            sh = self._client.open(settings.spreadsheet_name)
            self._worksheet = sh.worksheet(settings.sheet_tab_name)
        return self._worksheet

    def _get_contiguous_context_entries(self, ws) -> list[str]:
        """Returns stripped non-empty values starting at cell_context down to the first empty cell."""
        start_row, col = a1_to_rowcol(settings.cell_context)
        col_values = ws.col_values(col)

        entries: list[str] = []
        # col_values is 0-indexed, whereas start_row is 1-based
        for val in col_values[start_row - 1:]:
            cleaned = val.strip() if val else ""
            if not cleaned:
                break
            entries.append(cleaned)

        return entries

    def get_context(self, chat_id=None) -> str:
        """Reads learning context and vocabulary summary from cell A10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_context).value
        return val.strip() if val else ""

    def read_full_context(self, chat_id=None) -> str:
        """Reads and joins all context from cell_context down to the first empty cell."""
        ws = self._get_worksheet()
        entries = self._get_contiguous_context_entries(ws)
        return "\n".join(entries)

    def update_context(self, text: str, chat_id=None) -> None:
        """Appends new context into the first empty cell starting at cell_context."""
        ws = self._get_worksheet()
        start_row, col = a1_to_rowcol(settings.cell_context)
        entries = self._get_contiguous_context_entries(ws)

        target_row = start_row + len(entries)
        target_cell = rowcol_to_a1(target_row, col)

        ws.update([[text]], target_cell)
        logger.info("Appended context to cell %s (length: %d)", target_cell, len(text))

    def replace_context(self, text: str, chat_id=None) -> None:
        """Archives existing context to the adjacent column, clears the column down, and writes new context."""
        ws = self._get_worksheet()
        start_row, col = a1_to_rowcol(settings.cell_context)

        # 1. Read full context and archive it in the cell immediately to the right (e.g., A10 -> B10)
        full_context = self.read_full_context()
        archive_cell = rowcol_to_a1(start_row, col + 1)
        ws.update([[full_context]], archive_cell)
        logger.info("Archived full context to %s (length: %d)", archive_cell, len(full_context))

        # 2. Clear all cells from cell_context down to the bottom of the column
        total_col_len = len(ws.col_values(col))
        if total_col_len >= start_row:
            end_cell = rowcol_to_a1(total_col_len, col)
            ws.batch_clear([f"{settings.cell_context}:{end_cell}"])
            logger.info("Cleared range %s:%s", settings.cell_context, end_cell)

        # 3. Write the new context into cell_context
        ws.update([[text]], settings.cell_context)
        logger.info("Replaced %s with new context (length: %d)", settings.cell_context, len(text))

    def get_exercise(self, chat_id=None) -> str:
        """Reads the current daily exercise from cell Z10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_exercise).value
        return val.strip() if val else ""

    def update_exercise(self, text: str, chat_id=None) -> None:
        """Writes the exercise to cell Z10."""
        ws = self._get_worksheet()
        ws.update([[text]], settings.cell_exercise)
        # New exercise: drop cached audio file_id (in-process).
        self.clear_audio_cache(chat_id)
        logger.info("Updated cell %s with exercise (length: %d)", settings.cell_exercise, len(text))

    def get_streak(self, chat_id=None) -> tuple[int, int]:
        """Reads (streak, max_streak) from the JSON stored in cell E10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_streak).value
        if not val:
            return 0, 0
        try:
            data = json.loads(val)
            return int(data.get("streak", 0)), int(data.get("max_streak", 0))
        except (ValueError, TypeError, AttributeError) as e:
            logger.warning("Could not parse streak data in cell %s: %s", settings.cell_streak, e)
            return 0, 0

    def update_streak(self, streak: int, max_streak: int, chat_id=None) -> None:
        """Writes the streak data as JSON to cell E10."""
        ws = self._get_worksheet()
        payload = json.dumps({"streak": streak, "max_streak": max_streak})
        ws.update([[payload]], settings.cell_streak)
        logger.info("Updated cell %s with streak data: %s", settings.cell_streak, payload)

    def get_last_run_date(self, chat_id=None) -> str | None:
        """Reads the last daily exercise run date (YYYY-MM-DD) from cell F10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_last_run).value
        return val.strip() if val else None

    def update_last_run_date(self, date_str: str, chat_id=None) -> None:
        """Writes the last daily exercise run date to cell F10."""
        ws = self._get_worksheet()
        ws.update([[date_str]], settings.cell_last_run)
        logger.info("Updated cell %s with last run date: %s", settings.cell_last_run, date_str)

    def get_conversation_status(self, chat_id: int | str) -> str:
        """Reads the conversation status from cell K10 (global cell)."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_conversation_status).value
        return val.strip() if val else ""

    def set_conversation_status(self, chat_id: int | str, status: str) -> None:
        """Writes the conversation status to cell K10 (empty = not in conversation mode)."""
        ws = self._get_worksheet()
        ws.update([[status]], settings.cell_conversation_status)
        logger.info(
            "Updated cell %s with conversation status: %r",
            settings.cell_conversation_status, status,
        )

    def get_conversation_history(self, chat_id: int | str) -> list[dict]:
        """Reads conversation history JSON from cell J10 (global cell)."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_conversation_history).value
        if not val:
            return []
        try:
            data = json.loads(val)
        except (ValueError, TypeError) as e:
            logger.warning(
                "Could not parse conversation history in cell %s: %s",
                settings.cell_conversation_history, e,
            )
            return []
        if not isinstance(data, list):
            logger.warning(
                "Conversation history in cell %s is not a list; ignoring.",
                settings.cell_conversation_history,
            )
            return []
        messages = [m for m in data if isinstance(m, dict)]
        return trim_conversation_history(messages)

    def set_conversation_history(self, chat_id: int | str, messages: list[dict]) -> None:
        """Writes conversation history JSON to cell J10, last 7 messages."""
        ws = self._get_worksheet()
        trimmed = trim_conversation_history(messages)
        payload = json.dumps(trimmed, ensure_ascii=False)
        ws.update([[payload]], settings.cell_conversation_history)
        logger.info(
            "Updated cell %s with conversation history (%d messages).",
            settings.cell_conversation_history, len(trimmed),
        )

# Descriptive alias: the Google Sheets implementation of the storage
# interface. Prefer this name in new code that wants to be explicit
# about the backend being used.
GoogleSheetsStorage = SheetsService
