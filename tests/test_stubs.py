"""
Tests for the shared test setup (tests/stubs.py) itself.

Regression tests for the import failures this setup fixes: with the
real libraries absent, submodule imports such as
``from gspread.utils import a1_to_rowcol`` must still work, because
the stubs are real packages.
"""
import importlib
import sys
import unittest
from unittest.mock import MagicMock

from tests.stubs import install_stubs


class TestStubs(unittest.TestCase):
    def test_install_is_idempotent(self):
        before = dict(sys.modules)
        install_stubs()
        install_stubs()
        # Re-running must not replace already-installed modules.
        for name, module in before.items():
            self.assertIs(sys.modules[name], module)

    def test_stubbed_submodule_imports_work(self):
        # Simulate a clean environment for gspread: drop the real/stub
        # modules, install stubs, then import the submodule.
        saved = {name: sys.modules.pop(name) for name in
                 ("gspread", "gspread.utils", "google", "google.genai")
                 if name in sys.modules}
        try:
            # Force the stub path even if the real libraries are installed.
            with unittest.mock.patch(
                "tests.stubs.importlib.util.find_spec", return_value=None
            ):
                install_stubs()
            utils = importlib.import_module("gspread.utils")
            self.assertTrue(callable(utils.a1_to_rowcol))
            self.assertTrue(callable(utils.rowcol_to_a1))
            genai = importlib.import_module("google.genai")
            self.assertIsInstance(genai.Client, MagicMock)
        finally:
            for name in ("gspread", "gspread.utils", "google", "google.genai"):
                sys.modules.pop(name, None)
            sys.modules.update(saved)
            install_stubs()


if __name__ == "__main__":
    unittest.main()
