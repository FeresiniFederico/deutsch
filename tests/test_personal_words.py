"""Tests for the /parola personal-words wizard (migration 0018)
and the /lezioni rename (no /lesson, no /lezione).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from handlers import personal_words as pw
from handlers.flashcards import parse_word_list
from services.oracle_storage import OracleStorage
from services.storage import PersonalWordsUnavailableError


class _FakeButton:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class _FakeMarkup:
    def __init__(self):
        self.keyboard = []

    def row(self, *buttons):
        self.keyboard.append(list(buttons))


class FakeStorage:
    """In-memory DB double; two instances can share one backing
    dict to simulate the two bot instances sharing Oracle."""

    def __init__(self, backing=None, personal="", common=""):
        self.db = backing if backing is not None else {
            "personal": {}, "wizard": {}, "common": {}}
        self.db.setdefault("common", {})
        if personal:
            self.db["personal"][123] = personal
        if common:
            self.db["common"][123] = common

    # telegram wiring surface
    def ensure_user(self, chat_id, username=None, first_name=None):
        return False

    def is_admin(self, chat_id):
        return False

    def get_user_tier(self, chat_id):
        return "free"

    def get_conversation_status(self, chat_id):
        return ""

    # wizard surface
    def get_personal_context(self, chat_id):
        return self.db["personal"].get(chat_id, "")

    def set_personal_context(self, chat_id, text):
        self.db["personal"][chat_id] = text

    def get_common_context(self, chat_id):
        return self.db.get("common", {}).get(chat_id, "")

    def get_personal_word_wizard(self, chat_id):
        state = self.db["wizard"].get(chat_id)
        return dict(state) if state else None

    def set_personal_word_wizard(self, chat_id, step, data):
        self.db["wizard"][chat_id] = {"step": step, "data": dict(data)}

    def clear_personal_word_wizard(self, chat_id):
        return self.db["wizard"].pop(chat_id, None) is not None


def _call(data, chat_id=123, user_id=123):
    call = MagicMock()
    call.id = "cb"
    call.data = data
    call.message.chat.id = chat_id
    call.message.message_id = 7
    call.from_user.id = user_id
    return call


class FakeBot:
    """Records sends/edits in chronological order."""

    def __init__(self):
        self.events = []  # (kind, text, markup)
        self.toasts = []

    def send_message(self, chat_id, text, **kwargs):
        self.events.append(
            ("send", text, kwargs.get("reply_markup")))
        sent = MagicMock()
        sent.message_id = 99
        return sent

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.events.append(
            ("edit", text, kwargs.get("reply_markup")))

    def answer_callback_query(self, call_id, text=None, **kwargs):
        self.toasts.append(text)

    def send_chat_action(self, chat_id, action):
        pass

    def reply_to(self, message, text, **kwargs):
        self.events.append(
            ("send", text, kwargs.get("reply_markup")))


class WizardTestCase(unittest.TestCase):
    def setUp(self):
        for name, fake in (("InlineKeyboardButton", _FakeButton),
                           ("InlineKeyboardMarkup", _FakeMarkup)):
            patcher = patch.object(pw, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bot = FakeBot()
        self.storage = FakeStorage()

    # -- helpers -------------------------------------------------
    def texts(self):
        return [text for _kind, text, _markup in self.bot.events]

    def last_text(self):
        return self.texts()[-1]

    def buttons(self):
        """(label, callback_data) of the most recent screen."""
        markups = [
            markup for _kind, _text, markup in self.bot.events
            if isinstance(markup, _FakeMarkup)]
        if not markups:
            return []
        return [(b.text, b.callback_data)
                for row in markups[-1].keyboard for b in row]

    def tap(self, label_part, storage=None):
        for label, data in self.buttons():
            if label_part in label:
                return pw.handle_personal_word_callback(
                    self.bot, _call(data), storage or self.storage)
        self.fail(f"no button containing {label_part!r}: "
                  f"{self.buttons()}")

    def type_text(self, text, storage=None):
        return pw.handle_personal_word_text(
            self.bot, storage or self.storage, 123, text)

    def open_add(self):
        self.assertTrue(
            pw.start_personal_words(self.bot, self.storage, 123))
        self.tap("Aggiungi")


class TestValidationAndParsing(unittest.TestCase):
    def test_validate_normalizes_and_accepts(self):
        self.assertEqual(
            pw.validate_entry("  der   Hund ", kind="german"),
            ("der Hund", None))
        self.assertEqual(
            pw.validate_entry("sich freuen auf", kind="german")[1],
            None)
        self.assertEqual(
            pw.validate_entry("l'appuntamento", kind="translation")[1],
            None)

    def test_validate_rejects(self):
        cases = [
            ("", "german"), ("   ", "translation"),
            ("der = Hund", "german"), ("cane\ngatto", "translation"),
            ("x" * 81, "german"), ("x" * 121, "translation"),
            ("12345", "german"), ("- der Hund", "german"),
            ("il cane:", "translation"), ("<b>cane</b>", "translation"),
        ]
        for text, kind in cases:
            with self.subTest(text=text, kind=kind):
                value, error = pw.validate_entry(text, kind=kind)
                self.assertIsNone(value)
                self.assertTrue(error)

    def test_entries_skip_headers_keep_order_and_duplicates(self):
        personal = (
            "Parole personali:\n"
            "- der Hund — il cane\n"
            "una riga di prosa\n"
            "der Hund = il cagnolino\n"
            "die Katze = il gatto"
        )
        entries = pw.personal_entries(personal)
        self.assertEqual(
            [(e["german"], e["italian"]) for e in entries],
            [("der Hund", "il cane"),
             ("der Hund", "il cagnolino"),
             ("die Katze", "il gatto")])
        # Whole-blob parser: later duplicate wins.
        self.assertEqual(
            pw.find_duplicate(personal, "DER HUND")["italian"],
            "il cagnolino")
        self.assertIsNone(pw.find_duplicate(personal, "das Haus"))

    def test_append_replace_remove_preserve_others(self):
        personal = "Parole:\nder Hund = il cane\n\ndie Katze = il gatto"
        self.assertEqual(
            pw.append_personal_line(personal, "das Haus = la casa"),
            personal + "\ndas Haus = la casa")
        self.assertEqual(
            pw.append_personal_line("", "das Haus = la casa"),
            "das Haus = la casa")
        replaced = pw.replace_personal_line(
            personal, 1, "der Hund = il cane",
            "der Hund = il cagnolino")
        self.assertEqual(
            replaced,
            "Parole:\nder Hund = il cagnolino\n\ndie Katze = il gatto")
        removed = pw.remove_personal_line(
            personal, 3, "die Katze = il gatto")
        self.assertEqual(
            removed, "Parole:\nder Hund = il cane\n")
        self.assertIsNone(pw.remove_personal_line(
            personal, 0, "das Haus = la casa"))


class TestAddWizard(WizardTestCase):
    def test_add_happy_path_appends_parseable_line(self):
        self.storage.db["personal"][123] = "die Katze = il gatto"
        self.assertTrue(
            pw.start_personal_words(self.bot, self.storage, 123))
        labels = [label for label, _ in self.buttons()]
        for expected in ("Aggiungi", "Modifica", "Elimina", "Annulla"):
            self.assertTrue(any(expected in label for label in labels))
        self.tap("Aggiungi")
        self.assertIn("parola tedesca", self.last_text())
        self.assertTrue(self.type_text("der Hund"))
        self.assertIn("traduzione", self.last_text())
        self.assertTrue(self.type_text("il cane"))
        self.assertIn("der Hund = il cane", self.last_text())
        labels = [label for label, _ in self.buttons()]
        for expected in ("Salva", "Correggi", "Annulla"):
            self.assertTrue(any(expected in label for label in labels))
        self.tap("Salva")
        personal = self.storage.get_personal_context(123)
        self.assertEqual(
            personal, "die Katze = il gatto\nder Hund = il cane")
        self.assertIn(
            {"front": "il cane", "back": "der Hund", "example": ""},
            parse_word_list(personal))
        self.assertIsNone(self.storage.get_personal_word_wizard(123))
        self.assertIn("Salvata", self.last_text())

    def test_add_invalid_input_reprompts_and_keeps_state(self):
        self.open_add()
        self.assertTrue(self.type_text("der = Hund"))
        self.assertIn("non può contenere", self.last_text())
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "add_word")
        self.assertTrue(self.type_text("der Hund"))
        self.assertTrue(self.type_text("x" * 121))
        self.assertIn("troppo lunga", self.last_text())
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "add_translation")
        self.assertTrue(self.type_text("il cane"))
        self.tap("Salva")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cane")

    def test_add_correggi_restarts_word_step(self):
        self.open_add()
        self.type_text("der Hunt")
        self.type_text("il cane")
        self.tap("Correggi")
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "add_word")
        self.type_text("der Hund")
        self.type_text("il cane")
        self.tap("Salva")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cane")

    def test_personal_duplicate_merges_translation_comma(self):
        # Federico example 2: common A=Aa, personal A=Ab,
        # adding A=Ac merges the personal line to A=Ab, Ac.
        self.storage.db["common"][123] = "der Hund = il cane"
        self.storage.db["personal"][123] = (
            "der Hund = il cagnolino\ndie Katze = il gatto")
        self.open_add()
        self.type_text("Der Hund")
        self.type_text("il cucciolo")
        self.assertIn("già nelle tue parole personali",
                      self.last_text())
        self.assertIn("der Hund = il cagnolino, il cucciolo",
                      self.last_text())
        self.tap("Salva")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cagnolino, il cucciolo\n"
            "die Katze = il gatto")
        self.assertIsNone(self.storage.get_personal_word_wizard(123))
        self.assertIn("Traduzione aggiunta", self.last_text())

    def test_common_only_different_translation_added_personal(self):
        # Federico example 1: common A=Ag, personal empty,
        # adding A=Ab puts A=Ab in the personal list.
        self.storage.db["common"][123] = "der Hund = il cane"
        self.open_add()
        self.type_text("der Hund")
        self.type_text("il cagnolino")
        self.assertIn("contesto comune", self.last_text())
        self.assertIn("der Hund = il cagnolino", self.last_text())
        self.tap("Salva")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cagnolino")

    def test_existing_translation_personal_or_common_no_write(self):
        for where in ("personal", "common"):
            with self.subTest(where=where):
                self.setUp()
                self.storage.db[where][123] = (
                    "der Hund = il cane, il cagnolino")
                self.open_add()
                self.type_text("der Hund")
                self.type_text("Il Cagnolino")
                self.assertIn("esiste già", self.last_text())
                self.assertEqual(
                    self.storage.get_personal_context(123),
                    "der Hund = il cane, il cagnolino"
                    if where == "personal" else "")
                self.assertIsNone(
                    self.storage.get_personal_word_wizard(123))

    def test_translation_regex_special_chars_match_literally(self):
        self.assertTrue(pw.translation_exists(
            "c++, ecc.", "c++"))
        self.assertTrue(pw.translation_exists(
            "c++, ecc.", "ecc."))
        self.assertFalse(pw.translation_exists(
            "c++, eccx", "ecc."))
        self.assertFalse(pw.translation_exists(
            "il cagnolino", "cane"))
        # Whole stored value containing a comma still matches.
        self.assertTrue(pw.translation_exists(
            "il contributo, la quota", "il contributo, la quota"))

    def test_save_recheck_merges_word_appeared_while_previewing(self):
        self.open_add()
        self.type_text("der Hund")
        self.type_text("il cucciolo")
        # Appears in personal between preview and Salva.
        self.storage.db["personal"][123] = "der Hund = il cane"
        self.tap("Salva")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cane, il cucciolo")

    def test_save_recheck_existing_translation_no_write(self):
        self.open_add()
        self.type_text("der Hund")
        self.type_text("il cane")
        self.storage.db["common"][123] = "der Hund = il cane"
        self.tap("Salva")
        self.assertIn("esiste già", self.last_text())
        self.assertEqual(self.storage.get_personal_context(123), "")
        self.assertIsNone(self.storage.get_personal_word_wizard(123))

    def test_cancel_by_text_and_by_button(self):
        self.open_add()
        self.type_text("der Hund")
        self.assertTrue(self.type_text("annulla"))
        self.assertIn("annullata", self.last_text())
        self.assertIsNone(self.storage.get_personal_word_wizard(123))
        self.assertEqual(self.storage.get_personal_context(123), "")
        # Typed input is no longer intercepted.
        self.assertFalse(self.type_text("der Hund"))

        self.open_add()
        self.tap("Annulla")
        self.assertIsNone(self.storage.get_personal_word_wizard(123))

    def test_button_step_typed_text_is_reminder_not_solution(self):
        pw.start_personal_words(self.bot, self.storage, 123)
        self.assertTrue(self.type_text("Ich bin müde."))
        self.assertTrue(any("pulsanti" in t for t in self.texts()))
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"], "menu")

    def test_double_save_tap_appends_once(self):
        self.open_add()
        self.type_text("der Hund")
        self.type_text("il cane")
        save_data = [data for label, data in self.buttons()
                     if "Salva" in label][0]
        pw.handle_personal_word_callback(
            self.bot, _call(save_data), self.storage)
        pw.handle_personal_word_callback(
            self.bot, _call(save_data), self.storage)
        self.assertEqual(
            self.storage.get_personal_context(123),
            "der Hund = il cane")

    def test_expired_wizard_tells_user_once(self):
        self.storage.db["wizard"][123] = {
            "step": "add_word", "data": {}, "expired": True}
        # FakeStorage returns the stored dict as-is.
        self.assertTrue(self.type_text("der Hund"))
        self.assertIn("/parola", self.last_text())
        self.assertIsNone(self.storage.get_personal_word_wizard(123))
        self.assertFalse(self.type_text("der Hund"))

    def test_stale_callback_without_state(self):
        self.assertTrue(pw.handle_personal_word_callback(
            self.bot, _call("pw:add"), self.storage))
        toast = self.bot.toasts[-1]
        self.assertIn("/parola", toast)


class TestEditDeleteWizard(WizardTestCase):
    PERSONAL = (
        "Parole personali:\n"
        "der Hund = il cane\n"
        "die Katze = il gatto\n"
        "das Haus = la casa"
    )

    def setUp(self):
        super().setUp()
        self.storage.db["personal"][123] = self.PERSONAL

    def open_search(self, label):
        pw.start_personal_words(self.bot, self.storage, 123)
        self.tap(label)
        self.assertIn("Scrivi la parola", self.last_text())

    def test_search_matches_regex_case_insensitive_both_sides(self):
        entries = pw.personal_entries(self.PERSONAL)
        self.assertEqual(
            [e["german"] for e in pw.search_entries(entries, "KATZ")],
            ["die Katze"])
        self.assertEqual(
            [e["german"] for e in pw.search_entries(entries, "casa")],
            ["das Haus"])
        self.assertEqual(
            [e["german"] for e in pw.search_entries(entries, "a")],
            ["der Hund", "die Katze", "das Haus"])
        # Query is literal, not a user-controlled regex.
        self.assertEqual(pw.search_entries(entries, "der.*"), [])
        self.assertEqual(pw.search_entries(entries, ""), [])

    def test_edit_right_then_left_both_changed(self):
        self.open_search("Modifica")
        self.type_text("katz")
        self.tap("die Katze")
        self.assertIn("traduzione in italiano", self.last_text())
        self.type_text("la gatta")
        self.assertIn("parola in tedesco", self.last_text())
        self.type_text("die Mieze")
        self.assertIn("Tutto ok", self.last_text())
        self.assertIn("die Katze = il gatto", self.last_text())
        self.assertIn("die Mieze = la gatta", self.last_text())
        self.assertEqual(
            self.storage.get_personal_context(123),
            "Parole personali:\n"
            "der Hund = il cane\n"
            "die Mieze = la gatta\n"
            "das Haus = la casa")
        self.assertIsNone(self.storage.get_personal_word_wizard(123))

    def test_edit_keep_right_change_left(self):
        self.open_search("Modifica")
        self.type_text("hund")
        self.tap("der Hund")
        self.tap("Mantieni uguale")
        self.assertIn("parola in tedesco", self.last_text())
        self.type_text("der Welpe")
        self.assertEqual(
            self.storage.get_personal_context(123),
            "Parole personali:\n"
            "der Welpe = il cane\n"
            "die Katze = il gatto\n"
            "das Haus = la casa")

    def test_edit_change_right_keep_left(self):
        self.open_search("Modifica")
        self.type_text("haus")
        self.tap("das Haus")
        self.type_text("la casa grande")
        self.tap("Mantieni uguale")
        self.assertIn("Tutto ok", self.last_text())
        self.assertEqual(
            self.storage.get_personal_context(123),
            "Parole personali:\n"
            "der Hund = il cane\n"
            "die Katze = il gatto\n"
            "das Haus = la casa grande")

    def test_edit_keep_both_is_noop_ok(self):
        self.open_search("Modifica")
        self.type_text("katze")
        self.tap("die Katze")
        self.tap("Mantieni uguale")
        self.tap("Mantieni uguale")
        self.assertIn("Tutto ok", self.last_text())
        self.assertEqual(
            self.storage.get_personal_context(123), self.PERSONAL)

    def test_delete_direct_no_confirmation(self):
        self.open_search("Elimina")
        self.type_text("hund")
        self.tap("der Hund")
        self.assertIn("Eliminata", self.last_text())
        self.assertEqual(
            self.storage.get_personal_context(123),
            "Parole personali:\n"
            "die Katze = il gatto\n"
            "das Haus = la casa")
        self.assertIsNone(self.storage.get_personal_word_wizard(123))

    def test_search_no_results_stays_on_search(self):
        self.open_search("Elimina")
        self.type_text("zzzz")
        self.assertIn("Nessuna parola", self.last_text())
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "delete_search")
        self.type_text("hund")
        self.assertTrue(
            any("der Hund" in l for l, _ in self.buttons()))

    def test_search_too_many_matches_asks_refine(self):
        self.storage.db["personal"][123] = "\n".join(
            f"Wort{i} = parola{i}" for i in range(30))
        self.open_search("Modifica")
        self.type_text("wort")
        self.assertIn("troppe", self.last_text())
        self.assertIn("30", self.last_text())
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "edit_search")
        self.type_text("Wort2")
        selections = [d for _l, d in self.buttons()
                      if d.startswith("pw:sel:")]
        self.assertEqual(len(selections), 11)  # Wort2, Wort20-29

    def test_results_new_search_and_stale_button(self):
        self.open_search("Modifica")
        self.type_text("a")
        stale = [data for label, data in self.buttons()
                 if "die Katze" in label][0]
        self.type_text("haus")  # new search from results step
        self.assertTrue(
            any("das Haus" in l for l, _ in self.buttons()))
        pw.handle_personal_word_callback(
            self.bot, _call(stale), self.storage)
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "edit_results")
        self.tap("Nuova ricerca")
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "edit_search")

    def test_empty_list_offers_add(self):
        self.storage.db["personal"][123] = ""
        pw.start_personal_words(self.bot, self.storage, 123)
        self.tap("Modifica")
        self.assertIn("Non hai ancora parole", self.last_text())
        self.tap("Aggiungi")
        self.assertEqual(
            self.storage.get_personal_word_wizard(123)["step"],
            "add_word")


class TestMultiInstanceAndUnavailable(WizardTestCase):
    def test_wizard_continues_on_other_instance(self):
        backing = {"personal": {}, "wizard": {}}
        instance_a = FakeStorage(backing)
        instance_b = FakeStorage(backing)
        pw.start_personal_words(self.bot, instance_a, 123)
        self.tap("Aggiungi", storage=instance_a)
        self.assertTrue(self.type_text("der Hund", instance_a))
        # Next step lands on the other instance.
        self.assertTrue(self.type_text("il cane", instance_b))
        self.tap("Salva", storage=instance_b)
        self.assertEqual(
            instance_a.get_personal_context(123),
            "der Hund = il cane")

    def test_edit_search_continues_on_other_instance(self):
        backing = {"personal": {123: "der Hund = il cane\n"
                                     "die Katze = il gatto"},
                   "wizard": {}}
        instance_a = FakeStorage(backing)
        instance_b = FakeStorage(backing)
        pw.start_personal_words(self.bot, instance_a, 123)
        self.tap("Modifica", storage=instance_a)
        self.assertTrue(self.type_text("katz", instance_a))
        # Selection + edit steps land on the other instance;
        # state (incl. matches) comes from the shared DB row.
        self.tap("die Katze", storage=instance_b)
        self.assertTrue(self.type_text("la gatta", instance_b))
        self.tap("Mantieni uguale", storage=instance_a)
        self.assertEqual(
            instance_b.get_personal_context(123),
            "der Hund = il cane\ndie Katze = la gatta")

    def test_unavailable_table_visible_and_never_intercepts(self):
        class Unavailable(FakeStorage):
            def get_personal_word_wizard(self, chat_id):
                raise PersonalWordsUnavailableError("0018")

            def set_personal_word_wizard(self, chat_id, step, data):
                raise PersonalWordsUnavailableError("0018")

        storage = Unavailable()
        self.assertFalse(
            pw.start_personal_words(self.bot, storage, 123))
        self.assertIn("non è ancora disponibile", self.last_text())
        self.assertFalse(
            pw.handle_personal_word_text(
                self.bot, storage, 123, "der Hund"))


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.rowcount = 0

    def close(self):
        pass

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def execute(self, sql, params=None):
        s = " ".join(sql.upper().split())
        self.db["sql"].append(s)
        self.rows = []
        self.rowcount = self.db.get("rowcount", 1)
        if self.db.get("missing"):
            raise RuntimeError(
                "ORA-00942: table or view does not exist")
        if s.startswith("SELECT STEP, PAYLOAD"):
            # IS JSON column: oracledb returns it decoded.
            payload = self.db.get(
                "payload", {"german": "der Hund"})
            self.rows = [("add_translation", payload, 1)]


class _FakeConn:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _FakeCursor(self.db)

    def commit(self):
        pass

    def rollback(self):
        pass


class _FakePool:
    def __init__(self, db):
        self.db = db

    def acquire(self):
        return _FakeConn(self.db)

    def release(self, conn):
        pass


class TestOracleWizard(unittest.TestCase):
    def _storage(self, db):
        storage = OracleStorage(
            user="u", password="p", dsn="d",
            pool_factory=lambda: _FakePool(db))
        storage.ensure_user = lambda cid: False
        return storage

    def test_wizard_sql_shapes(self):
        db = {"sql": []}
        storage = self._storage(db)
        self.assertEqual(
            storage.get_personal_word_wizard(123),
            {"step": "add_translation",
             "data": {"german": "der Hund"}, "expired": False})
        storage.set_personal_word_wizard(
            123, "menu", {})
        self.assertTrue(storage.clear_personal_word_wizard(123))
        joined = " ".join(db["sql"])
        self.assertIn("CASE WHEN EXPIRES_AT > SYSTIMESTAMP", joined)
        self.assertIn("MERGE INTO PERSONAL_WORD_WIZARD", joined)
        self.assertIn("INTERVAL '30' MINUTE", joined)
        self.assertIn("DELETE FROM PERSONAL_WORD_WIZARD", joined)

    def test_wizard_payload_dict_not_repr(self):
        # Live bug: payload {"page": 0, "query": ""} arrived as
        # dict, _text() repr broke json.loads, state read as
        # None and every tap said "sessione scaduta".
        db = {"sql": [], "payload": {"query": "katz",
                                     "matches": [{"german": "x"}]}}
        state = self._storage(db).get_personal_word_wizard(123)
        self.assertEqual(state["data"]["query"], "katz")
        self.assertEqual(state["data"]["matches"][0]["german"], "x")

    def test_clear_reports_no_state(self):
        db = {"sql": [], "rowcount": 0}
        self.assertFalse(
            self._storage(db).clear_personal_word_wizard(123))

    def test_missing_table_unavailable(self):
        db = {"sql": [], "missing": True}
        storage = self._storage(db)
        with self.assertRaises(PersonalWordsUnavailableError):
            storage.get_personal_word_wizard(123)
        with self.assertRaises(PersonalWordsUnavailableError):
            storage.set_personal_word_wizard(123, "menu", {})
        with self.assertRaises(PersonalWordsUnavailableError):
            storage.clear_personal_word_wizard(123)


class TestCommandRenameWiring(WizardTestCase):
    """Through register_handlers: /lezioni only, /parola wizard."""

    def _handlers(self, storage=None):
        from handlers.telegram import register_handlers

        bot = MagicMock()
        captured = {"callbacks": []}

        def message_handler(func=None):
            def decorator(fn):
                captured["message"] = fn
                return fn
            return decorator

        def callback_handler(func=None):
            def decorator(fn):
                captured["callbacks"].append((func, fn))
                return fn
            return decorator

        bot.message_handler.side_effect = message_handler
        bot.callback_query_handler.side_effect = callback_handler
        if storage is None:
            storage = FakeStorage()
        register_handlers(
            bot=bot, storage=storage, gemini=MagicMock(),
            trigger_morning_task_fn=MagicMock(),
        )
        return bot, captured, storage

    def _message(self, text, chat_id=123):
        message = MagicMock()
        message.text = text
        message.chat.id = chat_id
        message.message_id = 1
        message.from_user.username = "anna"
        message.from_user.first_name = "Anna"
        return message

    def test_lezioni_only_lesson_and_lezione_fall_through(self):
        _bot, captured, _storage = self._handlers()
        with patch("handlers.telegram.send_lesson_list") as lessons, \
                patch("handlers.telegram.handle_lesson_text_answer",
                      return_value=False), \
                patch("handlers.telegram.threading.Thread") as thread:
            for text in ("/lezioni", "lezioni", "/lezioni@BotName"):
                captured["message"](self._message(text))
            self.assertEqual(lessons.call_count, 3)
            self.assertEqual(thread.call_count, 0)
            # Removed aliases fall through to normal handling:
            # idle free text gets the practice prompt, never
            # an exercise-solution correction thread.
            for text in ("/lesson", "/lezione", "lesson", "lezione"):
                captured["message"](self._message(text))
            self.assertEqual(lessons.call_count, 3)
            self.assertEqual(thread.call_count, 0)

    def test_parola_opens_wizard_incl_botname(self):
        _bot, captured, _storage = self._handlers()
        with patch("handlers.telegram.start_personal_words") as start:
            for text in ("/parola", "parola", "/parola@BotName"):
                captured["message"](self._message(text))
            self.assertEqual(start.call_count, 3)

    def test_wizard_intercepts_and_settings_escape(self):
        bot, captured, storage = self._handlers()
        pw_handlers = [
            fn for func, fn in captured["callbacks"]
            if func(MagicMock(data="pw:add"))]
        self.assertEqual(len(pw_handlers), 1)
        with patch("handlers.telegram.send_level_picker") as picker, \
                patch("handlers.telegram.handle_lesson_text_answer",
                      return_value=False), \
                patch("handlers.telegram.threading.Thread") as thread:
            captured["message"](self._message("/parola"))
            self.assertEqual(
                storage.get_personal_word_wizard(123)["step"], "menu")
            pw_handlers[0](_call("pw:add"))
            captured["message"](self._message("der Hund"))
            self.assertEqual(
                storage.get_personal_word_wizard(123)["step"],
                "add_translation")
            # Typed input went to the wizard, not the correction.
            self.assertEqual(thread.call_count, 0)
            # Settings command escapes and clears the wizard.
            captured["message"](self._message("/livello"))
            picker.assert_called_once()
            self.assertIsNone(storage.get_personal_word_wizard(123))

    def test_help_and_menus_say_lezioni_and_parola(self):
        from handlers.telegram import format_supported_inputs
        from services.telegram_ux import PUBLIC_COMMANDS

        help_text = format_supported_inputs()
        self.assertIn("/lezioni", help_text)
        self.assertIn("/parola", help_text)
        self.assertNotIn("/lesson", help_text)
        self.assertNotIn("/lezione ", help_text)
        names = [c for c, _d in PUBLIC_COMMANDS]
        self.assertIn("lezioni", names)
        self.assertIn("parola", names)
        self.assertNotIn("lesson", names)
        self.assertNotIn("lezione", names)


if __name__ == "__main__":
    unittest.main()
