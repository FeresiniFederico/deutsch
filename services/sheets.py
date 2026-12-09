"""
Google Sheets interaction service.

This is the default implementation of the storage interface
(``services.storage.StorageService``). Its behaviour is unchanged
from the original Sheets integration; other backends can replace
it by implementing the same interface.
"""
import logging
import gspread
from gspread.utils import a1_to_rowcol, rowcol_to_a1
from config import settings
from services.storage import StorageService

logger = logging.getLogger(__name__)


class SheetsService(StorageService):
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

    def get_context(self) -> str:
        """Reads learning context and vocabulary summary from cell A10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_context).value
        return val.strip() if val else ""

    def read_full_context(self) -> str:
        """Reads and joins all context from cell_context down to the first empty cell."""
        ws = self._get_worksheet()
        entries = self._get_contiguous_context_entries(ws)
        return "\n".join(entries)

    def update_context(self, text: str) -> None:
        """Appends new context into the first empty cell starting at cell_context."""
        ws = self._get_worksheet()
        start_row, col = a1_to_rowcol(settings.cell_context)
        entries = self._get_contiguous_context_entries(ws)

        target_row = start_row + len(entries)
        target_cell = rowcol_to_a1(target_row, col)

        ws.update([[text]], target_cell)
        logger.info("Appended context to cell %s (length: %d)", target_cell, len(text))

    def replace_context(self, text: str) -> None:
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

    def get_exercise(self) -> str:
        """Reads the current daily exercise from cell Z10."""
        ws = self._get_worksheet()
        val = ws.acell(settings.cell_exercise).value
        return val.strip() if val else ""

    def update_exercise(self, text: str) -> None:
        """Writes the exercise to cell Z10."""
        ws = self._get_worksheet()
        ws.update([[text]], settings.cell_exercise)
        logger.info("Updated cell %s with exercise (length: %d)", settings.cell_exercise, len(text))


# Descriptive alias: the Google Sheets implementation of the storage
# interface. Prefer this name in new code that wants to be explicit
# about the backend being used.
GoogleSheetsStorage = SheetsService
