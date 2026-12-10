"""
Storage interface for the German learning bot.

This module defines the contract that every storage backend must
implement, independently of where the data actually lives.

Today the only implementation is Google Sheets
(``services.sheets.SheetsService``, also exported as
``GoogleSheetsStorage``), and it is the default everywhere.
To migrate to a database or any other storage system in the future:

1. Create a new class implementing :class:`StorageService`
   (for example ``services/db_storage.py`` with a ``DbStorage`` class).
2. Return it from ``services.create_default_storage()`` — or pass it
   wherever a ``StorageService`` is expected.

No caller needs to change: the bot and the handlers only ever talk
to this interface, never to a concrete backend directly.

What is stored
---------------
Two kinds of data, in storage-neutral terms:

- **Context**: the learning context / vocabulary summary.
  In Google Sheets this is the block starting at cell A10 and
  continuing downwards until the first empty cell.
- **Exercise**: the current daily exercise, sent every morning or
  after an ``ancora`` message. In Google Sheets this is cell Z10.
- **Streak**: the current and maximum consecutive-day streak.
  In Google Sheets this is stored as JSON in cell E10.
- **Last run date**: the date (YYYY-MM-DD) of the last daily
  exercise run, used to run it at most once a day.
  In Google Sheets this is cell F10.
"""
from abc import ABC, abstractmethod


class StorageService(ABC):
    """Interface for reading and writing the bot's stored data."""

    # -- Context -----------------------------------------------------

    @abstractmethod
    def get_context(self) -> str:
        """Returns the current learning context.

        In Google Sheets: the value of the first context cell (A10),
        stripped, or an empty string when there is none.
        """

    @abstractmethod
    def read_full_context(self) -> str:
        """Returns the full learning context, as a single string.

        In Google Sheets: every contiguous context entry from A10
        downwards, joined with newlines.
        """

    @abstractmethod
    def update_context(self, text: str) -> None:
        """Adds ``text`` as a new context entry, after the existing ones.

        In Google Sheets: appends ``text`` into the first empty cell
        starting at A10.
        """

    @abstractmethod
    def replace_context(self, text: str) -> None:
        """Replaces the whole learning context with ``text``.

        In Google Sheets: archives the existing context to the adjacent
        column, clears the context column, and writes ``text`` at A10.
        """

    # -- Exercise ----------------------------------------------------

    @abstractmethod
    def get_exercise(self) -> str:
        """Returns the current daily exercise.

        In Google Sheets: the value of cell Z10, stripped, or an empty
        string when there is none.
        """

    @abstractmethod
    def update_exercise(self, text: str) -> None:
        """Stores ``text`` as the current daily exercise.

        In Google Sheets: writes ``text`` to cell Z10, replacing any
        previous exercise.
        """

    # -- Streak ------------------------------------------------------

    @abstractmethod
    def get_streak(self) -> tuple[int, int]:
        """Returns (current_streak, max_streak), or (0, 0) when unset.

        In Google Sheets: parsed from the JSON stored in cell E10.
        """

    @abstractmethod
    def update_streak(self, streak: int, max_streak: int) -> None:
        """Stores the current and maximum streak.

        In Google Sheets: writes both values as JSON to cell E10.
        """

    # -- Daily routine -----------------------------------------------

    @abstractmethod
    def get_last_run_date(self) -> str | None:
        """Returns the date (YYYY-MM-DD) of the last daily exercise
        run, or None when it has never run.

        In Google Sheets: the value of cell F10.
        """

    @abstractmethod
    def update_last_run_date(self, date_str: str) -> None:
        """Stores ``date_str`` (YYYY-MM-DD) as the last daily
        exercise run date.

        In Google Sheets: writes ``date_str`` to cell F10.
        """
