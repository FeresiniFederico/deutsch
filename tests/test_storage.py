"""
Tests for the storage interface (services.storage.StorageService).

These verify the contract that lets the backend be swapped:
Google Sheets today, a database or anything else tomorrow.
"""
import sys
import unittest
from unittest.mock import MagicMock

# Provide mock stubs for external libraries if not installed in current environment
for mod in ["telebot", "telebot.types", "gspread", "gspread.utils", "google", "google.genai", "gtts", "apscheduler", "apscheduler.schedulers", "apscheduler.schedulers.background"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

from services.storage import StorageService
from services.sheets import SheetsService, GoogleSheetsStorage
from services import create_default_storage


class InMemoryStorage(StorageService):
    """Minimal in-memory implementation, proving the interface can be
    implemented without Google Sheets (as a future DB backend would)."""

    def __init__(self):
        self._context_entries = []
        self._archived_context = ""
        self._exercise = ""

    def get_context(self) -> str:
        return self._context_entries[0] if self._context_entries else ""

    def read_full_context(self) -> str:
        return "\n".join(self._context_entries)

    def update_context(self, text: str) -> None:
        self._context_entries.append(text)

    def replace_context(self, text: str) -> None:
        self._archived_context = self.read_full_context()
        self._context_entries = [text]

    def get_exercise(self) -> str:
        return self._exercise

    def update_exercise(self, text: str) -> None:
        self._exercise = text


class TestStorageInterface(unittest.TestCase):
    def test_sheets_is_the_default_implementation(self):
        self.assertTrue(issubclass(SheetsService, StorageService))
        self.assertIs(GoogleSheetsStorage, SheetsService)
        default = create_default_storage()
        self.assertIsInstance(default, StorageService)
        self.assertIsInstance(default, SheetsService)

    def test_interface_cannot_be_instantiated_directly(self):
        with self.assertRaises(TypeError):
            StorageService()

    def test_incomplete_implementation_cannot_be_instantiated(self):
        class PartialStorage(StorageService):
            def get_context(self) -> str:
                return ""

        with self.assertRaises(TypeError):
            PartialStorage()

    def test_in_memory_implementation_satisfies_the_contract(self):
        storage = InMemoryStorage()
        self.assertEqual(storage.get_context(), "")
        self.assertEqual(storage.get_exercise(), "")

        storage.update_context("Wortschatz A2")
        storage.update_context("Grammatik: Perfekt")
        self.assertEqual(storage.get_context(), "Wortschatz A2")
        self.assertEqual(storage.read_full_context(), "Wortschatz A2\nGrammatik: Perfekt")

        storage.replace_context("Neuer Kontext")
        self.assertEqual(storage.read_full_context(), "Neuer Kontext")

        storage.update_exercise("Übung 1: ...")
        self.assertEqual(storage.get_exercise(), "Übung 1: ...")


if __name__ == "__main__":
    unittest.main()
