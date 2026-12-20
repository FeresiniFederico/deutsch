"""
Tests for Oracle storage, DB-backed access, backend selection, /start.

No live DB: a fake in-memory pool/cursor implements just enough SQL
dispatch to verify per-user isolation, idempotent registration, tier
expiry, context merge and conversation history logic.
"""
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from services.access import AccessTier, DbAccessService
from services.oracle_storage import OracleStorage
from services.storage import CONVERSATION_STATUS


class FakeDB:
    def __init__(self):
        self.users = {}
        self.contexts = {
            "A1": "TBD: common A1 word list to be authored/migrated.",
            "A2": "Parole A2:\n- der Bahnhof — la stazione",
        }
        # Legacy deprecated table rows: code must never read them.
        self.words = []          # (chat_id, word, translation, seq)
        self.user_exercises = []  # [chat_id, custom_content, seq, answered]
        self.sessions = []       # dicts
        self.messages = []       # dicts
        self.current_schemas = []  # ALTER SESSION ... values seen
        self.seq = 0
        self.roles = {"user": 100, "admin": 9999}
        self.settings = {}

    def next_seq(self):
        self.seq += 1
        return self.seq


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def close(self):
        pass

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def execute(self, sql, params=None):
        p = params or {}
        s = " ".join(sql.upper().split())
        db = self.db
        self.rows = []
        if s.startswith("ALTER SESSION SET CURRENT_SCHEMA="):
            db.current_schemas.append(s.rsplit("=", 1)[1])
        elif s.startswith("SELECT R.ROLE_VALUE FROM USERS U"):
            u = db.users.get(p["chat_id"])
            self.rows = ([(db.roles[u["role_code"]],)]
                         if u and u.get("role_code") in db.roles else [])
        elif s.startswith("SELECT SETTING_VALUE FROM APP_SETTINGS"):
            v=db.settings.get("registration_open")
            self.rows=[(v,)] if v is not None else []
        elif s.startswith("MERGE INTO APP_SETTINGS"):
            db.settings["registration_open"]=p["setting_value"]
        elif s.startswith("SELECT TIER, TIER_EXPIRES_AT FROM USERS"):
            u = db.users.get(p["chat_id"])
            self.rows = [(u["tier"], u["tier_expires_at"])] if u else []
        elif s.startswith("SELECT CHAT_ID FROM USERS"):
            self.rows = [(p["chat_id"],)] if p["chat_id"] in db.users else []
        elif s.startswith("INSERT INTO USERS"):
            db.users[p["chat_id"]] = {
                "username": p.get("username"), "first_name": p.get("first_name"),
                "level": "A1", "tier": "free", "tier_expires_at": None,
                "status": "idle", "streak": 0, "max_streak": 0,
                "last_run_date": None,
                "personal_context": p.get("personal_context"),
                "last_word_of_day": None,
                "last_word_of_day_date": None,
                # Explicit in INSERT; DB default is also 'user'.
                "role_code": "user" if "'USER'" in s else None,
            }
        elif s.startswith("UPDATE USERS SET LAST_SEEN_AT"):
            u = db.users[p["chat_id"]]
            u["username"] = p.get("username") or u["username"]
            u["first_name"] = p.get("first_name") or u["first_name"]
        elif s.startswith("SELECT LEVEL_CODE, PERSONAL_CONTEXT FROM USERS"):
            u = db.users.get(p["chat_id"])
            self.rows = ([(u["level"], u["personal_context"])]
                         if u else [])
        elif s.startswith("SELECT LEVEL_CODE FROM USERS"):
            u = db.users.get(p["chat_id"])
            self.rows = [(u["level"],)] if u else []
        elif s.startswith("SELECT LAST_WORD_OF_DAY, LAST_WORD_OF_DAY_DATE FROM USERS"):
            u = db.users.get(p["chat_id"])
            self.rows = ([(u["last_word_of_day"],
                           u["last_word_of_day_date"])] if u else [])
        elif s.startswith("UPDATE USERS SET LAST_WORD_OF_DAY"):
            u = db.users[p["chat_id"]]
            u["last_word_of_day"] = p["word"]
            # set_last_word (manual command) has no date_str: it
            # must leave the morning date untouched.
            if "date_str" in p:
                u["last_word_of_day_date"] = datetime.strptime(
                    p["date_str"], "%Y-%m-%d").date()
        elif s.startswith("SELECT PERSONAL_CONTEXT FROM USERS"):
            u = db.users.get(p["chat_id"])
            self.rows = [(u["personal_context"],)] if u else []
        elif s.startswith("UPDATE USERS SET PERSONAL_CONTEXT"):
            db.users[p["chat_id"]]["personal_context"] = (
                p["personal_context"])
        elif s.startswith("SELECT CONTEXT_TEXT FROM CONTEXT_LEVELS"):
            # Missing level row reads as no row, like Oracle.
            self.rows = ([(db.contexts[p["level_code"]],)]
                         if p["level_code"] in db.contexts else [])
        # Deliberately no USER_WORDS / UPDATE CONTEXT_LEVELS
        # branch: touching the deprecated per-word table or
        # mutating the common list from user code must fail.
        elif s.startswith("SELECT UE.CUSTOM_CONTENT"):
            rows = [(c, None, "answered" if answered else None)
                    for cid, c, seq, answered in
                    sorted(db.user_exercises, key=lambda x: -x[2])
                    if cid == p["chat_id"]]
            self.rows = rows[:1]
        elif s.startswith("SELECT E.CONTENT FROM USERS"):
            self.rows = []
        elif s.startswith("INSERT INTO USER_EXERCISES"):
            # Oracle semantics: '' is NULL, so an empty marker
            # violates ck_ue_content. Reproduce it: fakes that
            # accept "" hid the broken clear for weeks.
            if not p["custom_content"]:
                raise Exception(
                    "ORA-02290: check constraint ck_ue_content")
            db.user_exercises.append(
                [p["chat_id"], p["custom_content"],
                 db.next_seq(), False])
        elif s.startswith("UPDATE USER_EXERCISES SET ANSWERED_AT"):
            rows = [r for r in db.user_exercises
                    if r[0] == p["chat_id"]]
            if rows:
                latest = max(rows, key=lambda x: x[2])
                if not latest[3]:
                    latest[3] = True
        elif s.startswith("UPDATE USERS SET CURRENT_EXERCISE_ID"):
            pass  # legacy pointer cleared; fake has none
        elif s.startswith("SELECT STREAK, MAX_STREAK FROM USERS"):
            u = db.users[p["chat_id"]]
            self.rows = [(u["streak"], u["max_streak"])]
        elif s.startswith("UPDATE USERS SET STREAK"):
            u = db.users[p["chat_id"]]
            u["streak"], u["max_streak"] = p["streak"], p["max_streak"]
        elif s.startswith("SELECT LAST_RUN_DATE FROM USERS"):
            self.rows = [(db.users[p["chat_id"]]["last_run_date"],)]
        elif s.startswith("UPDATE USERS SET LAST_RUN_DATE"):
            db.users[p["chat_id"]]["last_run_date"] = datetime.strptime(
                p["date_str"], "%Y-%m-%d").date()
        elif s.startswith("SELECT STATUS FROM USERS"):
            self.rows = [(db.users[p["chat_id"]]["status"],)]
        elif s.startswith("UPDATE USERS SET STATUS"):
            db.users[p["chat_id"]]["status"] = p["status"]
        elif s.startswith("SELECT SESSION_ID FROM CONVERSATION_SESSIONS"):
            active = [x for x in db.sessions
                      if x["chat_id"] == p["chat_id"] and x["status"] == "active"]
            self.rows = [(active[-1]["id"],)] if active else []
        elif s.startswith("INSERT INTO CONVERSATION_SESSIONS"):
            db.sessions.append({
                "id": db.next_seq(), "chat_id": p["chat_id"],
                "scenario": p.get("scenario"), "status": "active",
            })
        elif s.startswith("UPDATE CONVERSATION_SESSIONS"):
            for x in db.sessions:
                if x["chat_id"] == p["chat_id"] and x["status"] == "active":
                    x["status"] = "ended"
        elif s.startswith("DELETE FROM CONVERSATION_MESSAGES"):
            db.messages = [m for m in db.messages
                           if m["session_id"] != p["session_id"]]
        elif s.startswith("INSERT INTO CONVERSATION_MESSAGES"):
            db.messages.append({
                "id": db.next_seq(), "session_id": p["session_id"],
                "chat_id": p["chat_id"], "role": p["role"],
                "content": p["content"],
            })
        elif s.startswith("SELECT CONTENT, ROLE FROM CONVERSATION_MESSAGES"):
            rows = [(m["content"], m["role"]) for m in
                    sorted(db.messages, key=lambda x: -x["id"])
                    if m["session_id"] == p["session_id"]]
            self.rows = rows[:p["limit"]]
        else:  # pragma: no cover - guards against unimplemented SQL
            raise AssertionError(f"FakeDB cannot handle SQL: {s}")


class FakeConnection:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return FakeCursor(self.db)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakePool:
    def __init__(self, db):
        self.db = db

    def acquire(self):
        return FakeConnection(self.db)

    def release(self, conn):
        pass

    def close(self):
        pass


def make_storage(db=None):
    db = db or FakeDB()
    return OracleStorage(pool_factory=lambda: FakePool(db)), db


class TestCurrentSchema(unittest.TestCase):
    """Tables live in ADMIN; deutsch_app needs CURRENT_SCHEMA set
    on every pooled connection for unqualified names to resolve."""

    def test_session_callback_sets_current_schema_admin_by_default(self):
        storage = OracleStorage()
        connection = MagicMock()
        storage._session_callback(connection, None)
        connection.cursor.return_value.execute.assert_called_once_with(
            "ALTER SESSION SET CURRENT_SCHEMA=ADMIN")
        connection.cursor.return_value.close.assert_called_once_with()

    def test_custom_schema_normalised_and_invalid_rejected(self):
        connection = MagicMock()
        OracleStorage(schema="deutsch")._session_callback(connection)
        connection.cursor.return_value.execute.assert_called_once_with(
            "ALTER SESSION SET CURRENT_SCHEMA=DEUTSCH")
        # Empty disables the ALTER (tables owned by connecting user).
        disabled = MagicMock()
        OracleStorage(schema="")._session_callback(disabled)
        disabled.cursor.assert_not_called()
        # The name cannot be a bind variable, so reject anything
        # that is not a plain Oracle identifier.
        with self.assertRaises(ValueError):
            OracleStorage(schema="ADMIN; DROP TABLE users")

    def test_create_pool_wires_session_callback(self):
        captured = {}

        def fake_create_pool(**kwargs):
            captured.update(kwargs)
            return FakePool(FakeDB())

        fake_oracledb = SimpleNamespace(create_pool=fake_create_pool)
        storage = OracleStorage(
            user="deutsch_app", password="pw-sentinel",
            dsn="deutschdb_tp", wallet_dir="/tmp/wallet",
            wallet_password="wallet-sentinel")
        with patch.dict(sys.modules, {"oracledb": fake_oracledb}):
            with self.assertLogs("services.oracle_storage",
                                 level="INFO") as logs:
                storage._get_pool()
        self.assertTrue(callable(captured["session_callback"]))
        # Invoking the wired callback executes the ALTER SESSION.
        connection = MagicMock()
        captured["session_callback"](connection, None)
        connection.cursor.return_value.execute.assert_called_once_with(
            "ALTER SESSION SET CURRENT_SCHEMA=ADMIN")
        # Schema is logged (non-secret); credentials never are.
        joined = "\n".join(logs.output)
        self.assertIn("current_schema ADMIN", joined)
        self.assertNotIn("pw-sentinel", joined)
        self.assertNotIn("wallet-sentinel", joined)

    def test_schema_from_settings_defaults_to_admin(self):
        from services import _oracle_config_from_settings

        settings = SimpleNamespace(
            oracle_db_user="deutsch_app", oracle_db_password="x",
            oracle_db_dsn="deutschdb_tp", oracle_wallet_dir="/tmp/wallet",
            oracle_wallet_password="y", oracle_pool_max=10,
            telegram_chat_id="", oracle_db_schema="ADMIN")
        with patch("config.settings", settings):
            config = _oracle_config_from_settings()
        self.assertEqual(config["schema"], "ADMIN")
        self.assertEqual(OracleStorage(**config)._schema, "ADMIN")


class TestPoolMaxClamp(unittest.TestCase):
    """Free-tier ADB allows 30 sessions total; the pool cap of 12
    keeps two instances under it even if ORACLE_POOL_MAX is
    misconfigured."""

    def test_pool_max_clamped_to_12(self):
        self.assertEqual(OracleStorage(pool_max=20)._pool_max, 12)
        self.assertEqual(OracleStorage(pool_max=100)._pool_max, 12)

    def test_pool_max_within_cap_unchanged(self):
        self.assertEqual(OracleStorage(pool_max=10)._pool_max, 10)
        self.assertEqual(OracleStorage(pool_max=12)._pool_max, 12)
        self.assertEqual(OracleStorage()._pool_max, 10)
        self.assertEqual(OracleStorage(pool_max=0)._pool_max, 10)


class TestRegistration(unittest.TestCase):
    def test_new_user_registered_free_existing_preserved(self):
        storage, db = make_storage()
        self.assertTrue(storage.ensure_user(111, username="anna"))
        self.assertEqual(db.users[111]["tier"], "free")
        # New users start with an empty personal word-list blob.
        self.assertFalse(db.users[111]["personal_context"])
        db.users[111]["tier"] = "paying"
        db.users[111]["status"] = "conversation"
        self.assertFalse(storage.ensure_user(111, first_name="Anna"))
        self.assertEqual(db.users[111]["tier"], "paying")
        self.assertEqual(db.users[111]["status"], "conversation")
        self.assertEqual(db.users[111]["first_name"], "Anna")


class TestTierExpiry(unittest.TestCase):
    def test_paying_expired_blocked_and_unknown(self):
        storage, db = make_storage()
        storage.ensure_user(1)
        storage.ensure_user(2)
        storage.ensure_user(3)
        future = datetime.now(timezone.utc) + timedelta(days=10)
        past = datetime.now(timezone.utc) - timedelta(days=1)
        db.users[1].update(tier="paying", tier_expires_at=future)
        db.users[2].update(tier="paying", tier_expires_at=past)
        db.users[3].update(tier="blocked")
        access = DbAccessService(storage)
        self.assertIs(access.get_tier(1), AccessTier.PAYING)
        self.assertTrue(access.can_use_paying_features(1))
        self.assertIs(access.get_tier(2), AccessTier.FREE)
        self.assertIs(access.get_tier(3), AccessTier.BLOCKED)
        self.assertIs(access.get_tier(999), AccessTier.FREE)


class TestPerUserIsolation(unittest.TestCase):
    def test_context_words_exercise_streak_conversation(self):
        storage, db = make_storage()
        storage.ensure_user(1)
        storage.ensure_user(2)
        db.users[1]["level"] = "A2"
        db.users[2]["level"] = "A2"
        db.users[1]["personal_context"] = "- die Gemeinde — il comune"
        # Legacy user_words rows are deprecated: never merged.
        db.words.append((1, "der Flughafen", "l'aeroporto",
                         db.next_seq()))
        context1 = storage.get_context(1)
        self.assertIn("Parole A2:", context1)
        self.assertIn("Parole personali:\n- die Gemeinde", context1)
        self.assertNotIn("der Flughafen", context1)
        context2 = storage.get_context(2)
        self.assertIn("Parole A2:", context2)
        self.assertNotIn("die Gemeinde", context2)
        # Empty personal blob: exactly the common word list.
        self.assertEqual(context2, db.contexts["A2"])

        storage.update_exercise("Esercizio uno", chat_id=1)
        storage.update_exercise("Esercizio due", chat_id=2)
        self.assertEqual(storage.get_exercise(1), "Esercizio uno")
        self.assertEqual(storage.get_exercise(2), "Esercizio due")
        # Clear marks answered_at (Oracle '' = NULL made the
        # old empty-row marker fail ck_ue_content silently):
        # solved exercise must not resurrect, other user safe.
        storage.clear_current_exercise(1)
        self.assertEqual(storage.get_exercise(1), "")
        self.assertEqual(storage.get_exercise(2), "Esercizio due")
        storage.update_exercise("Esercizio tre", chat_id=1)
        self.assertEqual(storage.get_exercise(1), "Esercizio tre")

        storage.update_streak(5, 9, chat_id=1)
        self.assertEqual(storage.get_streak(1), (5, 9))
        self.assertEqual(storage.get_streak(2), (0, 0))
        storage.update_last_run_date("2026-12-14", chat_id=1)
        self.assertEqual(storage.get_last_run_date(1), "2026-12-14")
        self.assertIsNone(storage.get_last_run_date(2))

        storage.set_conversation_status(1, CONVERSATION_STATUS)
        storage.set_conversation_history(1, [
            {"role": "scenario", "text": "Al caffè"},
            {"role": "assistant", "text": "Hallo!", "text_it": "Ciao!"},
        ])
        self.assertEqual(storage.get_conversation_status(1), CONVERSATION_STATUS)
        self.assertEqual(storage.get_conversation_status(2), "")
        history = storage.get_conversation_history(1)
        self.assertEqual([m["role"] for m in history], ["scenario", "assistant"])
        self.assertEqual(storage.get_conversation_history(2), [])
        storage.set_conversation_status(1, "")
        self.assertEqual(storage.get_conversation_status(1), "")

    def test_placeholder_context_falls_back_to_word_list_and_history_capped(self):
        # Regression (2026-12-14): placeholder/empty level context
        # read as "", and run_morning_task then sent nothing —
        # "ancora" got no reply. get_context must never be empty;
        # it falls back to the built-in default word list.
        from services.oracle_storage import default_level_context

        storage, db = make_storage()
        storage.ensure_user(7)  # A1 placeholder context
        context = storage.get_context(7)
        self.assertTrue(context)
        self.assertEqual(context, default_level_context("A1"))
        self.assertIn("Parole A1:", context)
        # Empty text and a missing row fall back the same way,
        # and the personal blob still merges on top in full.
        db.contexts["A1"] = ""
        db.users[7]["personal_context"] = "- der Bahnhof — la stazione"
        context = storage.get_context(7)
        self.assertTrue(context.startswith("Parole A1:"))
        self.assertIn("Parole personali:\n- der Bahnhof", context)
        del db.contexts["A1"]
        self.assertIn("Parole A1:", storage.get_context(7))
        # Unknown level falls back to the A1 word list.
        db.users[7]["level"] = "C2"
        db.users[7]["personal_context"] = None
        self.assertEqual(storage.get_context(7),
                         default_level_context("A1"))
        storage.set_conversation_status(7, CONVERSATION_STATUS)
        storage.set_conversation_history(
            7, [{"role": "user", "text": f"msg {i}"} for i in range(10)])
        history = storage.get_conversation_history(7)
        self.assertEqual(len(history), 7)
        self.assertEqual(history[0]["text"], "msg 3")


class FakeClob:
    """Mimics an oracledb LOB: text only via .read()."""

    def __init__(self, text):
        self._text = text

    def read(self):
        return self._text


class TestWordListContext(unittest.TestCase):
    def test_full_personal_blob_over_50_lines_preserved(self):
        storage, db = make_storage()
        storage.ensure_user(1)
        db.users[1]["level"] = "A2"
        blob = "\n".join(f"- Wort{i} — parola{i}" for i in range(80))
        db.users[1]["personal_context"] = blob
        context = storage.get_context(1)
        # No 50-word cap: the whole blob, heading + every line.
        self.assertTrue(context.endswith(blob))
        self.assertEqual(context.count("- Wort"), 80)
        self.assertIn("\n\nParole personali:\n- Wort0", context)

    def test_clob_values_for_common_and_personal(self):
        storage, db = make_storage()
        storage.ensure_user(1)
        db.users[1]["level"] = "A2"
        db.contexts["A2"] = FakeClob("Parole A2:\n- der Zug — il treno")
        db.users[1]["personal_context"] = FakeClob(
            "- die Gemeinde — il comune")
        context = storage.get_context(1)
        self.assertIn("- der Zug", context)
        self.assertIn("Parole personali:\n- die Gemeinde", context)

    def test_update_and_replace_touch_personal_blob_only(self):
        storage, db = make_storage()
        storage.ensure_user(1)
        db.users[1]["level"] = "A2"
        common_before = db.contexts["A2"]
        storage.update_context("- neu — nuovo", chat_id=1)
        self.assertEqual(db.users[1]["personal_context"],
                         "- neu — nuovo")
        storage.update_context("- alt — vecchio", chat_id=1)
        self.assertEqual(db.users[1]["personal_context"],
                         "- neu — nuovo\n- alt — vecchio")
        storage.replace_context("- gut — bene", chat_id=1)
        self.assertEqual(db.users[1]["personal_context"],
                         "- gut — bene")
        self.assertEqual(db.contexts["A2"], common_before)

    def test_context_command_opens_rich_browser(self):
        from handlers.telegram import handle_context_command

        storage, db = make_storage()
        storage.ensure_user(9)
        db.users[9]["level"] = "A2"
        db.users[9]["personal_context"] = "\n".join(
            f"- Wort{i} — parola numero {i}" for i in range(250))
        bot = FakeBot()
        handle_context_command(bot, 9, storage)
        # One browsing page, not the merged blob in chunks:
        # header counts both lists, rows are parsed.
        self.assertEqual(len(bot.sent), 1)
        _chat, text = bot.sent[0]
        self.assertIn("Il tuo contesto · A2", text)
        self.assertIn("250 personali", text)
        self.assertNotIn("<pre>", text)
        self.assertIn("<b>der Bahnhof</b> — la stazione", text)
        self.assertNotIn("blockquote", text)
        self.assertNotIn("Wort249", text)


class TestBackendSelection(unittest.TestCase):
    def test_missing_config_fails_closed(self):
        from services import StorageConfigError, create_storage

        with self.assertLogs("services", level="CRITICAL"):
            with self.assertRaises(StorageConfigError):
                create_storage(oracle_config={})

    def test_configured_oracle_selected(self):
        from services import create_storage

        storage = create_storage(oracle_config={
            "user": "deutsch_app", "password": "x", "dsn": "deutschdb_tp",
            "wallet_dir": "/tmp/wallet", "wallet_password": "y",
        })
        self.assertIsInstance(storage, OracleStorage)

    def test_access_is_db_backed(self):
        from services import create_access_service

        storage, _db = make_storage()
        self.assertIsInstance(create_access_service(storage), DbAccessService)


class FakeBot:
    def __init__(self):
        self.handler = None
        self.replies = []
        self.sent = []

    def message_handler(self, func=None):
        def decorator(fn):
            self.handler = fn
            return fn
        return decorator

    def callback_query_handler(self, func=None):
        def decorator(fn):
            self.callback_handler = fn
            return fn
        return decorator

    def reply_to(self, message, text, **kwargs):
        self.replies.append(text)

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))


def make_message(text, chat_id=555):
    return SimpleNamespace(
        text=text, chat=SimpleNamespace(id=chat_id), message_id=1,
        from_user=SimpleNamespace(username="anna", first_name="Anna"),
    )


class TestStartCommand(unittest.TestCase):
    def _dispatch(self, storage, text="/start", chat_id=555):
        from handlers.telegram import register_handlers

        bot = FakeBot()
        register_handlers(bot=bot, storage=storage, gemini=MagicMock(),
                          trigger_morning_task_fn=MagicMock(),
                          access=DbAccessService(storage))
        bot.handler(make_message(text, chat_id))
        return bot

    def test_start_registers_new_user_free_and_welcomes(self):
        storage, db = make_storage()
        bot = self._dispatch(storage)
        self.assertIn(555, db.users)
        self.assertEqual(db.users[555]["tier"], "free")
        self.assertEqual(db.users[555]["username"], "anna")
        self.assertTrue(any("Benvenuto" in r for r in bot.replies))
        self.assertTrue(any("traduzione" in r for r in bot.replies))

    def test_start_existing_user_idempotent(self):
        storage, db = make_storage()
        storage.ensure_user(555)
        db.users[555]["tier"] = "paying"
        bot = self._dispatch(storage)
        self.assertEqual(db.users[555]["tier"], "paying")
        self.assertTrue(any("Bentornato" in r for r in bot.replies))

    def test_first_other_message_auto_registers_once(self):
        storage, db = make_storage()
        bot = self._dispatch(storage, text="?")
        self.assertIn(555, db.users)
        self.assertTrue(bot.replies)



class TestLevelAndWordOfDay(unittest.TestCase):
    def test_get_user_level_from_db_row(self):
        storage, db = make_storage()
        storage.ensure_user(111)
        self.assertEqual(storage.get_user_level(111), "A1")
        db.users[111]["level"] = "B1"
        self.assertEqual(storage.get_user_level(111), "B1")
        # Unknown chat auto-registers, default level A1.
        self.assertEqual(storage.get_user_level(222), "A1")

    def test_last_word_of_day_roundtrip(self):
        storage, db = make_storage()
        storage.ensure_user(111)
        self.assertIsNone(storage.get_last_word_of_day(111))
        storage.set_last_word_of_day("der Bahnhof", "2026-12-15", 111)
        self.assertEqual(
            storage.get_last_word_of_day(111),
            ("der Bahnhof", "2026-12-15"),
        )
        # Per-user isolation.
        storage.ensure_user(222)
        self.assertIsNone(storage.get_last_word_of_day(222))

    def test_set_last_word_keeps_morning_date(self):
        storage, db = make_storage()
        storage.ensure_user(111)
        storage.set_last_word_of_day("die Wolke", "2026-12-15", 111)
        storage.set_last_word("der Blitz", 111)
        self.assertEqual(
            storage.get_last_word_of_day(111),
            ("der Blitz", "2026-12-15"),
        )



class TestUserRoles(unittest.TestCase):
    def test_new_user_defaults_to_user_role(self):
        storage, db = make_storage()
        storage.ensure_user(111)
        self.assertEqual(db.users[111]["role_code"], "user")
        self.assertEqual(storage.get_user_role_value(111), 100)
        self.assertFalse(storage.is_admin(111))

    def test_admin_role_value_and_unknown_chat(self):
        storage, db = make_storage()
        storage.ensure_user(111)
        db.users[111]["role_code"] = "admin"
        self.assertEqual(storage.get_user_role_value(111), 9999)
        self.assertTrue(storage.is_admin(111))
        self.assertEqual(storage.get_user_role_value(999), 0)
        self.assertFalse(storage.is_admin(999))

    def test_registration_guard_persists_in_app_settings(self):
        storage, db = make_storage()
        self.assertTrue(storage.is_registration_open())
        self.assertTrue(storage.set_registration_open(False))
        self.assertFalse(storage.is_registration_open())
        self.assertFalse(storage.set_registration_open(False))
        self.assertFalse(storage.set_registration_open(True))
        self.assertTrue(storage.is_registration_open())
        storage.ensure_user(111)
        self.assertTrue(storage.is_user_registered(111))
        self.assertFalse(storage.is_user_registered(222))

if __name__ == "__main__":
    unittest.main()
