"""
Tests for the storage interface (services.storage.StorageService).

Oracle Autonomous Database is the sole backend; missing
Oracle configuration fails closed (StorageConfigError).
"""

import os
import sys

# Make the repository root importable, then install the shared test
# stubs (see tests/stubs.py) before importing any production module.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


from services.storage import StorageService
from services.oracle_storage import OracleStorage
from services import (
    StorageConfigError,
    create_default_storage,
    create_storage,
)


class InMemoryStorage(StorageService):
    """Minimal in-memory implementation of the interface."""

    def __init__(self):
        self._context_entries = []
        self._archived_context = ""
        self._exercise = ""
        self._streak = (0, 0)
        self._last_run_date = None
        self._conversation_status = {}
        self._conversation_history = {}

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

    def get_streak(self) -> tuple[int, int]:
        return self._streak

    def update_streak(self, streak: int, max_streak: int) -> None:
        self._streak = (streak, max_streak)

    def get_last_run_date(self) -> str | None:
        return self._last_run_date

    def update_last_run_date(self, date_str: str) -> None:
        self._last_run_date = date_str

    def get_conversation_status(self, chat_id) -> str:
        return self._conversation_status.get(chat_id, "")

    def set_conversation_status(self, chat_id, status: str) -> None:
        self._conversation_status[chat_id] = status

    def get_conversation_history(self, chat_id) -> list:
        from services.storage import trim_conversation_history

        return trim_conversation_history(self._conversation_history.get(chat_id, []))

    def set_conversation_history(self, chat_id, messages: list) -> None:
        from services.storage import trim_conversation_history

        self._conversation_history[chat_id] = trim_conversation_history(messages)


class TestStorageInterface(unittest.TestCase):
    def test_oracle_is_the_only_implementation(self):
        self.assertTrue(issubclass(OracleStorage, StorageService))
        oracle_config = {
            "user": "deutsch_app", "password": "x", "dsn": "deutschdb_tp",
            "wallet_dir": "/tmp/wallet", "wallet_password": "y",
        }
        with patch("services._oracle_config_from_settings",
                   return_value=oracle_config):
            default = create_default_storage()
        self.assertIsInstance(default, OracleStorage)

    def test_missing_config_fails_closed(self):
        # No fallback backend: critical log + StorageConfigError,
        # so the process exits instead of serving wrong state.
        with patch("services._oracle_config_from_settings",
                   return_value={}):
            with self.assertLogs("services", level="CRITICAL"):
                with self.assertRaises(StorageConfigError):
                    create_default_storage()
        with self.assertLogs("services", level="CRITICAL"):
            with self.assertRaises(StorageConfigError):
                create_storage(oracle_config={"user": "u"})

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


class TestStreakAndLastRun(unittest.TestCase):
    def test_streak_and_last_run_roundtrip(self):
        storage = InMemoryStorage()
        self.assertEqual(storage.get_streak(), (0, 0))
        self.assertIsNone(storage.get_last_run_date())

        storage.update_streak(5, 12)
        storage.update_last_run_date("2026-11-15")
        self.assertEqual(storage.get_streak(), (5, 12))
        self.assertEqual(storage.get_last_run_date(), "2026-11-15")

    def test_state_logic_uses_storage(self):
        """The streak rules from state.py now run on storage, not a file."""
        from state import get_last_run_date, get_streak, save_last_run_date

        storage = InMemoryStorage()
        save_last_run_date(storage, "2026-11-15")
        self.assertEqual(get_last_run_date(storage), "2026-11-15")
        self.assertEqual(get_streak(storage), (1, 1))

        save_last_run_date(storage, "2026-11-16")  # consecutive day
        self.assertEqual(get_streak(storage), (2, 2))

        save_last_run_date(storage, "2026-11-16")  # same day: no change
        self.assertEqual(get_streak(storage), (2, 2))

        save_last_run_date(storage, "2026-11-20")  # gap: reset, max kept
        self.assertEqual(get_streak(storage), (1, 2))
        self.assertEqual(get_last_run_date(storage), "2026-11-20")


if __name__ == "__main__":
    unittest.main()
