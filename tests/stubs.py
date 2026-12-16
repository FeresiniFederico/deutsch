"""
Shared test setup: stubs for external libraries.

Root cause of the failures this file fixes
-------------------------------------------
Every test file used to install its own stubs like this::

    for mod in ["telebot", "google", ...]:
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

That is broken in two ways:

1. ``MagicMock()`` is not a package (it has no ``__path__``), so any
   ``from google import genai`` in the production code fails
   with ``ModuleNotFoundError: No module named 'google.genai';
   'google' is not a package``.
2. The stubs replaced real, installed dependencies unconditionally,
   so the tests never exercised the real libraries even when they
   were available.

``install_stubs()`` fixes both:

- It only stubs a module when it cannot be imported at all
  (``importlib.util.find_spec`` returns ``None``), so with the
  project's dependencies installed the real libraries are used.
- When it does stub, it installs a real ``types.ModuleType`` with
  ``__path__ = []`` for packages, registers every submodule in
  ``sys.modules`` up front, and gives the stubbed names
  ``MagicMock`` attributes — so submodule imports work.

Call it at the top of every test file, before importing any
production module. It is idempotent.
"""
import importlib.util
import os
import sys
import types
from unittest.mock import MagicMock

# External modules the bot imports, as (module, is_package) pairs.
# Submodules are listed explicitly so they exist in sys.modules
# before any production import tries to load them.
_MODULES = [
    ("telebot", True),
    ("telebot.types", False),
    ("google", True),
    ("google.genai", False),
    ("gtts", False),
    ("weasyprint", False),
    ("apscheduler", True),
    ("apscheduler.schedulers", True),
    ("apscheduler.schedulers.background", False),
    ("dotenv", False),
]


def _make_stub(name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    # Packages need __path__ so submodule imports resolve against them.
    if any(parent == name for parent, _ in _MODULES):
        module.__path__ = []  # type: ignore[attr-defined]
    return module


def install_stubs() -> None:
    # Dummy Oracle config (never connected: pool is lazy) so
    # importing bot.py succeeds in tests -- create_storage now
    # fails closed when Oracle config is missing. Real values
    # in the environment always win (setdefault).
    for key, value in {
        "ORACLE_DB_USER": "test_user",
        "ORACLE_DB_PASSWORD": "test_password",
        "ORACLE_DB_DSN": "testdb_tp",
        "ORACLE_WALLET_DIR": "/tmp/test-wallet",
    }.items():
        os.environ.setdefault(key, value)
    """Install package-correct stubs for external libs that are missing."""
    for name, _is_package in _MODULES:
        if name in sys.modules:
            continue
        if importlib.util.find_spec(name) is not None:
            continue
        stub = _make_stub(name)
        sys.modules[name] = stub
        # Give the stub MagicMock attributes, so e.g. ``telebot``
        # exposes ``TeleBot`` when the real library is absent.
        # Attributes are created lazily by __getattr__ on ModuleType?
        # No — ModuleType has no such hook, so use a module __class__
        # that forwards unknown attributes to a MagicMock.
        stub.__class__ = _StubModule


class _StubModule(types.ModuleType):
    """A module that returns a MagicMock for any attribute access."""

    def __getattr__(self, name: str):
        mock = MagicMock(name=f"{self.__name__}.{name}")
        setattr(self, name, mock)
        return mock
