"""Tests for lesson chapters + deterministic exercises (0017).

Engine (services/lessons.py), handler flow with an in-memory
storage double (handlers/lessons.py), Oracle SQL shapes, seed
validation incl. gap-position insertion.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock

from handlers import lessons as lh
from services import lesson_rich, lessons as engine
from services.oracle_storage import OracleStorage
from services.storage import LessonsUnavailableError


def _exercise(eid, etype, payload, prompt="Prompt?", position=10):
    return {
        "exercise_id": eid, "slug": f"ex{eid}", "position": position,
        "exercise_type": etype, "prompt": prompt,
        "payload": payload, "explanation_it": "Spiegazione.",
    }


CHAPTER = {
    "chapter_id": 5, "level_code": "A2", "slug": "perfekt",
    "position": 10, "title_it": "Perfekt", "content": "Contenuto",
    "content_version": 1, "exercise_count": 3,
}
EXERCISES = [
    _exercise(1, "multiple_choice",
              {"options": ["bin", "habe"], "correct_index": 0}),
    _exercise(2, "fill_blank", {"accepted": ["sind"]}, position=20),
    _exercise(3, "translation",
              {"accepted": ["Ich gehe heute"]}, position=30),
]


class FakeLessonStorage:
    """In-memory lesson storage mirroring Oracle semantics."""

    def __init__(self, chapters=None, exercises=None, level="A2"):
        self.level = level
        self.chapters = chapters if chapters is not None else [
            {**CHAPTER, "completed": True},
            {**CHAPTER, "chapter_id": 6, "slug": "dativo",
             "position": 25, "title_it": "Dativo inserito",
             "completed": False},
            {**CHAPTER, "chapter_id": 7, "slug": "modali",
             "position": 30, "title_it": "Modali",
             "completed": False},
        ]
        self.exercises = exercises if exercises is not None else [
            dict(e) for e in EXERCISES]
        self.sessions = {}
        self.progress = {}
        self.next_session = 100

    def get_user_level(self, chat_id):
        return self.level

    def list_lesson_chapters(self, chat_id, level):
        return sorted(
            [c for c in self.chapters if c["level_code"] == level],
            key=lambda c: (c["position"], c["slug"]))

    def get_lesson_chapter(self, chapter_id):
        for chapter in self.chapters:
            if chapter["chapter_id"] == chapter_id:
                return chapter
        return None

    def list_lesson_exercises(self, chapter_id):
        return sorted(self.exercises, key=lambda e: e["position"])

    def start_lesson_session(self, chat_id, chapter_id, ids):
        for session in self.sessions.values():
            if session["chat_id"] == chat_id and \
                    session["state"] == "active":
                session["state"] = "abandoned"
        self.next_session += 1
        sid = self.next_session
        self.sessions[sid] = {
            "session_id": sid, "chat_id": chat_id,
            "chapter_id": chapter_id, "state": "active",
            "exercise_ids": list(ids), "current_idx": 0,
            "correct_count": 0, "partial_answer": None,
        }
        return sid

    def get_lesson_session(self, chat_id, session_id):
        session = self.sessions.get(session_id)
        if session and session["chat_id"] == chat_id:
            return dict(session)
        return None

    def get_active_lesson_session(self, chat_id):
        for session in self.sessions.values():
            if session["chat_id"] == chat_id and \
                    session["state"] == "active":
                return dict(session)
        return None

    def advance_lesson_session(self, session_id, expected_idx, delta):
        session = self.sessions[session_id]
        if session["state"] != "active" or \
                session["current_idx"] != expected_idx:
            return False
        session["current_idx"] += 1
        session["correct_count"] += delta
        session["partial_answer"] = None
        return True

    def finish_lesson_session(self, chat_id, session_id):
        session = self.sessions.get(session_id)
        if not session or session["state"] != "active" or \
                session["current_idx"] < len(session["exercise_ids"]):
            return None
        session["state"] = "finished"
        total = len(session["exercise_ids"])
        correct = session["correct_count"]
        progress = self.progress.setdefault(
            (chat_id, session["chapter_id"]),
            {"attempts": 0, "completed": False})
        progress["attempts"] += 1
        if correct == total:
            progress["completed"] = True
        return {"correct": correct, "total": total,
                "completed": progress["completed"],
                "attempts": progress["attempts"]}

    def abandon_lesson_sessions(self, chat_id):
        for session in self.sessions.values():
            if session["chat_id"] == chat_id:
                session["state"] = "abandoned"


def _call(data, chat_id=123):
    call = MagicMock()
    call.id = "cb1"
    call.data = data
    call.message.chat.id = chat_id
    call.message.message_id = 7
    return call


def _sent_texts(bot):
    texts = []
    for call in bot.send_message.call_args_list:
        texts.append(call.args[1])
    for call in bot.edit_message_text.call_args_list:
        texts.append(call.args[0])
    return texts


class TestEngine(unittest.TestCase):
    def test_normalize_umlaut_and_punctuation(self):
        self.assertEqual(
            engine.normalize_text("  Ich gehe ins Kino. "),
            "ich gehe ins kino")
        self.assertTrue(engine.check_text(
            {"accepted": ["schön"]}, "schoen"))
        self.assertTrue(engine.check_text(
            {"accepted": ["groß"]}, "GROSS"))
        self.assertFalse(engine.check_text(
            {"accepted": ["bin"]}, "habe"))

    def test_all_types_check(self):
        self.assertTrue(engine.check_choice(
            {"options": ["a", "b"], "correct_index": 1}, 0, [1, 0]))
        self.assertTrue(engine.check_text(
            {"accepted": ["Ich gehe"]}, "ich gehe."))
        # Legacy ordering rows (pre-reseed) become typed answers.
        legacy = {"exercise_type": "ordering",
                  "payload": {"tokens": ["Ich", "gehe", "heute"]}}
        payload = engine.parse_payload(legacy)
        self.assertEqual(legacy["exercise_type"], "translation")
        self.assertEqual(payload, {"accepted": ["Ich gehe heute"]})

    def test_shuffle_deterministic_per_session(self):
        self.assertEqual(
            engine.shuffled_indices(1, 2, 6),
            engine.shuffled_indices(1, 2, 6))
        self.assertEqual(
            sorted(engine.shuffled_indices(9, 2, 6)), list(range(6)))

    def test_payload_validation(self):
        with self.assertRaises(engine.LessonPayloadError):
            engine.parse_payload(
                {"exercise_type": "multiple_choice",
                 "payload": {"options": ["a"], "correct_index": 0}})
        with self.assertRaises(engine.LessonPayloadError):
            engine.parse_payload(
                {"exercise_type": "nope", "payload": {}})
        payload = engine.parse_payload(
            {"exercise_type": "article",
             "payload": {"correct_index": 2}})
        self.assertEqual(payload["options"], ["der", "die", "das"])


class TestSeed(unittest.TestCase):
    def test_seed_file_valid_and_gap_insert(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(engine.validate_seed(data), [])
        # Insert a chapter at position 15 between 10 and 20.
        data["levels"]["A2"]["chapters"].append({
            "slug": "inserito", "position": 15,
            "title_it": "Inserito", "content": "x",
            "exercises": [],
        })
        self.assertEqual(engine.validate_seed(data), [])
        # Duplicate position is rejected.
        data["levels"]["A2"]["chapters"][-1]["position"] = 10
        self.assertTrue(engine.validate_seed(data))

    def test_a1_lesson_5_tables_survive_telegram_chunks(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "preposizioni-di-luogo-hotel-citta")
        content = chapter["content"]
        # Aligned Telegram tables for every dative paradigm.
        # Articles, ein/kein and possessives are explicit
        # two-column Nominativo | Dativo transformations.
        self.assertGreaterEqual(content.count("<pre>"), 8)
        self.assertEqual(
            content.count("Nominativo"), content.count("Dativo"))
        self.assertGreaterEqual(content.count("Nominativo"), 4)
        for row in (
                "der (masch.)   dem",
                "die (plurale)  den (+ -n)",
                "eine (femm.)  einer",
                "keine (plurale)  keinen",
                "mein (m./n.)    meinem",
                "meine (femm.)   meiner",
                "eure (plur.)    euren",
                "Ihre (femm.)    Ihrer",
                "zu  + der = zur",
                "nach       a / dopo",
                "gegenüber  di fronte a",
                "zwischen  tra / fra"):
            self.assertIn(row, content)
        # The naive message splitter must not cut a table or
        # the expandable error box in half.
        for part in lh._chunks(content):
            self.assertEqual(part.count("<pre>"),
                             part.count("</pre>"))
            self.assertEqual(part.count("<blockquote"),
                             part.count("</blockquote>"))

    def test_a1_lesson_5_rich_html_native_tables(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "preposizioni-di-luogo-hotel-citta")
        rich = lesson_rich.lesson_rich_html(chapter["content"])
        # Every aligned paradigm becomes a native table; only
        # the Wem schema example stays preformatted.
        self.assertGreaterEqual(rich.count("<table bordered striped>"), 10)
        self.assertEqual(rich.count("<pre>"), 1)
        # Articles, ein, kein and possessives: explicit
        # two-column Nominativo | Dativo native tables.
        self.assertGreaterEqual(
            rich.count(
                "<tr><th>Nominativo</th><th>Dativo</th></tr>"), 4)
        for row in (
                "<tr><td>der (masch.)</td><td>dem</td></tr>",
                "<tr><td>die (femm.)</td><td>der</td></tr>",
                "<tr><td>das (neutro)</td><td>dem</td></tr>",
                "<tr><td>die (plurale)</td><td>den (+ -n)</td></tr>",
                "<tr><td>ein (masch.)</td><td>einem</td></tr>",
                "<tr><td>eine (femm.)</td><td>einer</td></tr>",
                "<tr><td>kein (neutro)</td><td>keinem</td></tr>",
                "<tr><td>keine (plurale)</td><td>keinen</td></tr>",
                "<tr><td>mein (m./n.)</td><td>meinem</td></tr>",
                "<tr><td>deine (femm.)</td><td>deiner</td></tr>",
                "<tr><td>seine (plur.)</td><td>seinen</td></tr>",
                "<tr><td>ihre (femm.)</td><td>ihrer</td></tr>",
                "<tr><td>unser (m./n.)</td><td>unserem</td></tr>",
                "<tr><td>eure (plur.)</td><td>euren</td></tr>",
                "<tr><td>Ihre (femm.)</td><td>Ihrer</td></tr>"):
            self.assertIn(row, rich)
        # Always-dative and place prepositions: two-column
        # Tedesco | Italiano native tables.
        self.assertGreaterEqual(
            rich.count(
                "<tr><th>Tedesco</th><th>Italiano</th></tr>"), 2)
        for row in (
                "<tr><td>mit</td><td>con</td></tr>",
                "<tr><td>von</td><td>da / di</td></tr>",
                "<tr><td>zu</td><td>a</td></tr>",
                "<tr><td>bei</td><td>da / presso</td></tr>",
                "<tr><td>nach</td><td>a / dopo</td></tr>",
                "<tr><td>aus</td><td>da</td></tr>",
                "<tr><td>seit</td><td>da</td></tr>",
                "<tr><td>gegenüber</td><td>di fronte a</td></tr>",
                "<tr><td>neben</td><td>accanto a</td></tr>",
                "<tr><td>zwischen</td><td>tra / fra</td></tr>"):
            self.assertIn(row, rich)
        self.assertIn(
            "<tr><td>zu</td><td>+</td><td>der</td><td>=</td>"
            "<td>zur</td></tr>", rich)
        self.assertIn("<h2>📚 Lezione A1", rich)
        self.assertIn("<hr><h3>1. Gli articoli al dativo</h3>", rich)

    def test_a1_lesson_6_pronoun_table_then_restaurant(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "pronomi-accusativo-cibo-ristorante")
        content = chapter["content"]
        # 12, not the usual 10: accusative pronouns, every
        # dative pronoun and restaurant phrases all need room.
        self.assertEqual(len(chapter["exercises"]), 12)
        by_slug = {e["slug"]: e for e in chapter["exercises"]}
        # Every dative pronoun is a correct answer somewhere:
        # mir (contrast with mich), dir, ihr, euch, uns,
        # ihm + ihnen, formal Ihnen.
        self.assertIn(
            "Du hilfst mir.",
            by_slug["a11-06-03"]["payload"]["options"][
                by_slug["a11-06-03"]["payload"]["correct_index"]])
        self.assertEqual(
            by_slug["a11-06-06"]["payload"]["accepted"],
            ["Ich gebe dir die Speisekarte"])
        self.assertEqual(
            by_slug["a11-06-07"]["payload"]["accepted"], ["ihr"])
        self.assertEqual(
            by_slug["a11-06-08"]["payload"]["accepted"], ["euch"])
        self.assertIn(
            "dativo", by_slug["a11-06-08"]["prompt"])
        self.assertEqual(
            by_slug["a11-06-10"]["payload"]["accepted"], ["uns"])
        self.assertEqual(
            by_slug["a11-06-11"]["payload"]["accepted"],
            ["ihm ihnen", "ihm, ihnen"])
        formal = by_slug["a11-06-12"]
        self.assertEqual(formal["payload"]["accepted"], ["Ihnen"])
        # Capital Ihnen (Lei) must not accept lowercase ihnen
        # (loro): the payload is case-sensitive.
        self.assertTrue(engine.check_text(formal["payload"], "Ihnen"))
        self.assertFalse(engine.check_text(formal["payload"], "ihnen"))
        exercise_4 = next(
            e for e in chapter["exercises"]
            if e["slug"] == "a11-06-04")
        self.assertIn(
            "articolo indeterminativo accusativo maschile "
            "(ein → einen)", exercise_4["prompt"])
        self.assertEqual(
            exercise_4["payload"]["accepted"], ["einen"])
        exercise_9 = next(
            e for e in chapter["exercises"]
            if e["slug"] == "a11-06-09")
        self.assertEqual(
            exercise_9["payload"]["accepted"],
            ["Magst du Käse? Ja, ich mag ihn",
             "Magst du den Käse? Ja, ich mag ihn"])
        self.assertIn("in generale", exercise_9["explanation_it"])
        self.assertIn("specifico", exercise_9["explanation_it"])
        # Three-column pronoun paradigm in the classic seed,
        # so the fallback shows the same transformation.
        self.assertIn(
            "Nominativo  Accusativo  Dativo", content)
        for row in (
                "ich         mich        mir",
                "du          dich        dir",
                "er          ihn         ihm",
                "sie (lei)   sie         ihr",
                "es          es          ihm",
                "wir         uns         uns",
                "ihr         euch        euch",
                "sie (loro)  sie         ihnen",
                "Sie         Sie         Ihnen"):
            self.assertIn(row, content)
        # Restaurant examples come after the pronoun table.
        self.assertLess(
            content.index("Nominativo  Accusativo  Dativo"),
            content.index("<b>3. Al ristorante</b>"))
        self.assertLess(
            content.index("<b>3. Al ristorante</b>"),
            content.index("Ich möchte eine Suppe"))
        for part in lh._chunks(content):
            self.assertEqual(part.count("<pre>"),
                             part.count("</pre>"))
            self.assertEqual(part.count("<blockquote"),
                             part.count("</blockquote>"))

        rich = lesson_rich.lesson_rich_html(content)
        self.assertIn(
            "<tr><th>Nominativo</th><th>Accusativo</th>"
            "<th>Dativo</th></tr>", rich)
        for row in (
                "<tr><td>ich</td><td>mich</td><td>mir</td></tr>",
                "<tr><td>du</td><td>dich</td><td>dir</td></tr>",
                "<tr><td>er</td><td>ihn</td><td>ihm</td></tr>",
                "<tr><td>sie (lei)</td><td>sie</td><td>ihr</td></tr>",
                "<tr><td>es</td><td>es</td><td>ihm</td></tr>",
                "<tr><td>wir</td><td>uns</td><td>uns</td></tr>",
                "<tr><td>ihr</td><td>euch</td><td>euch</td></tr>",
                "<tr><td>sie (loro)</td><td>sie</td>"
                "<td>ihnen</td></tr>",
                "<tr><td>Sie</td><td>Sie</td><td>Ihnen</td></tr>"):
            self.assertIn(row, rich)
        self.assertLess(
            rich.index("<th>Nominativo</th>"),
            rich.index("3. Al ristorante"))
        self.assertLess(
            rich.index("3. Al ristorante"),
            rich.index("Ich möchte eine Suppe"))

    def test_a1_lesson_8_separable_verbs_table_and_coverage(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "verbi-separabili")
        content = chapter["content"]
        # Back to the usual 10: core grammar only.  The
        # verb-translation matching and other recall/redundant
        # items were removed because long multiple-choice
        # options overflow Telegram buttons on screen.
        self.assertEqual(len(chapter["exercises"]), 10)
        self.assertEqual(
            [e["slug"] for e in chapter["exercises"]],
            ["a12-08-01", "a12-08-03", "a12-08-04",
             "a12-08-06", "a12-08-09", "a12-08-14",
             "a12-08-15", "a12-08-16", "a12-08-17",
             "a12-08-18"])
        self.assertFalse(any(
            e["exercise_type"] == "multiple_choice"
            for e in chapter["exercises"]))
        verbs = ("aufstehen", "anfangen", "anrufen", "einkaufen",
                 "fernsehen", "mitkommen", "zurückkommen",
                 "aufräumen", "ausgehen", "teilnehmen")
        # One native table under the daily-routine paragraph with
        # every verb; no duplicate frequent-verbs table.
        self.assertNotIn("Verbi separabili frequenti", content)
        rich = lesson_rich.lesson_rich_html(content)
        self.assertIn(
            "<tr><th>Verbo</th><th>Prefisso</th>"
            "<th>Italiano</th><th>Esempio (separato)</th></tr>",
            rich)
        for row in (
                "<tr><td>aufstehen</td><td>auf-</td>"
                "<td>alzarsi</td>"
                "<td>Ich stehe früh auf.</td></tr>",
                "<tr><td>zurückkommen</td><td>zurück-</td>"
                "<td>tornare</td>"
                "<td>Sie kommt morgen zurück.</td></tr>",
                "<tr><td>ausgehen</td><td>aus-</td>"
                "<td>uscire</td>"
                "<td>Wir gehen heute Abend aus.</td></tr>",
                "<tr><td>teilnehmen</td><td>teil-</td>"
                "<td>partecipare</td>"
                "<td>Ich nehme am Kurs teil.</td></tr>"):
            self.assertIn(row, rich)
        for verb in verbs:
            self.assertIn(f"<tr><td>{verb}</td>", rich)
        # Negation and modal question are taught, not only tested.
        self.assertIn("Ich rufe dich heute nicht an", content)
        self.assertIn("Ich kann morgen nicht mitkommen", content)
        self.assertIn("Kannst du morgen mitkommen?", content)
        # Core forms are correct exercise answers (accepted form
        # or the separated prefix itself).
        answers = []
        for exercise in chapter["exercises"]:
            payload = exercise["payload"]
            if "accepted" in payload:
                answers.extend(payload["accepted"])
            else:
                answers.append(
                    payload["options"][payload["correct_index"]])
        joined = " | ".join(answers)
        for form in ("auf", "fängt um acht Uhr an", "rufe dich",
                     "ein", "mit", "teil"):
            self.assertIn(form, joined)
        by_slug = {e["slug"]: e for e in chapter["exercises"]}
        # Typed modal + separable: infinitive stays unsplit.
        # Exercise 8/10 (a12-08-16): auch may precede morgen;
        # the correction note explains the emphasis shift.
        self.assertIn(
            "Kannst du morgen mitkommen",
            by_slug["a12-08-16"]["payload"]["accepted"])
        self.assertIn(
            "Kannst du morgen auch mitkommen",
            by_slug["a12-08-16"]["payload"]["accepted"])
        self.assertIn(
            "Kannst du auch morgen mitkommen",
            by_slug["a12-08-16"]["payload"]["accepted"])
        self.assertIn(
            "anche domani",
            by_slug["a12-08-16"]["explanation_it"])
        self.assertIn(
            "anche tu",
            by_slug["a12-08-16"]["explanation_it"])
        # Typed negation: nicht before the final prefix.
        self.assertIn(
            "Ich rufe dich heute nicht an",
            by_slug["a12-08-15"]["payload"]["accepted"])
        # zu-infinitive: zu wedged between prefix and verb, one
        # word; taught in a populated table, contrasted with the
        # bare modal infinitive, um ... zu as recognition only.
        self.assertIn(
            "<tr><th>Verbo</th><th>Con zu</th>"
            "<th>Italiano</th></tr>", rich)
        for row in (
                "<tr><td>anrufen</td><td>anzurufen</td>"
                "<td>telefonare a</td></tr>",
                "<tr><td>aufstehen</td><td>aufzustehen</td>"
                "<td>alzarsi</td></tr>",
                "<tr><td>einkaufen</td><td>einzukaufen</td>"
                "<td>fare la spesa</td></tr>",
                "<tr><td>fernsehen</td><td>fernzusehen</td>"
                "<td>guardare la TV</td></tr>",
                "<tr><td>mitkommen</td><td>mitzukommen</td>"
                "<td>venire insieme</td></tr>",
                "<tr><td>teilnehmen</td><td>teilzunehmen</td>"
                "<td>partecipare</td></tr>"):
            self.assertIn(row, rich)
        self.assertIn("prefisso + zu + verbo", content)
        self.assertIn("Ich muss früh aufstehen", content)
        self.assertIn("Es ist wichtig, früh aufzustehen", content)
        self.assertIn("um einzukaufen", content)
        self.assertIn("um dich anzurufen", content)
        # Typed zu exercises: anzurufen / aufzustehen as answers.
        self.assertIn(
            "Ich versuche, dich heute anzurufen",
            by_slug["a12-08-17"]["payload"]["accepted"])
        self.assertIn(
            "Ich versuche heute dich anzurufen",
            by_slug["a12-08-17"]["payload"]["accepted"])
        self.assertIn(
            "heute prima di dich",
            by_slug["a12-08-17"]["explanation_it"])
        self.assertIn(
            "tentativo di oggi",
            by_slug["a12-08-17"]["explanation_it"])
        self.assertIn(
            "telefonata di oggi",
            by_slug["a12-08-17"]["explanation_it"])
        self.assertIn(
            "Es ist wichtig, früh aufzustehen",
            by_slug["a12-08-18"]["payload"]["accepted"])

    def test_a1_lesson_10_conjunctions_verb_final(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "congiunzioni")
        content = chapter["content"]
        # Subordinating weil/dass/wenn are introduced here, not
        # deferred: the title names the verb-final rule.
        self.assertIn("weil/dass/wenn (verbo alla fine)",
                      chapter["title_it"])
        self.assertNotIn("lo vedrai più avanti", content)
        # 12, not the usual 10: four coordinating plus three
        # subordinating conjunctions, fronted-subordinate
        # inversion, modal clusters and separable prefixes
        # reattaching all need room. No long matching,
        # true/false or long sentence options: button-sized
        # options only.
        self.assertEqual(len(chapter["exercises"]), 12)
        for exercise in chapter["exercises"]:
            for option in exercise["payload"].get("options", []):
                self.assertLessEqual(len(option), 14, exercise)
        # One populated native table: every conjunction with
        # meaning, verb position and example, no empty cells.
        rich = lesson_rich.lesson_rich_html(content)
        self.assertIn(
            "<tr><th>Congiunzione</th><th>Significato</th>"
            "<th>Posizione del verbo</th><th>Esempio</th></tr>",
            rich)
        for row in (
                "<tr><td>und</td><td>e</td>"
                "<td>seconda posizione</td>"
                "<td>Ich arbeite und er lernt.</td></tr>",
                "<tr><td>denn</td><td>perché, infatti</td>"
                "<td>seconda posizione</td>"
                "<td>Ich bleibe, denn ich bin müde.</td></tr>",
                "<tr><td>weil</td><td>perché</td>"
                "<td>alla fine</td>"
                "<td>Ich bleibe, weil ich müde bin.</td></tr>",
                "<tr><td>dass</td><td>che</td>"
                "<td>alla fine</td>"
                "<td>Ich glaube, dass er kommt.</td></tr>",
                "<tr><td>wenn</td><td>se, quando</td>"
                "<td>alla fine</td>"
                "<td>Wenn ich Zeit habe, komme ich.</td></tr>"):
            self.assertIn(row, rich)
        self.assertNotIn("<td></td>", rich)
        # Taught, not only tested: denn/weil contrast, modal
        # cluster, separable prefix reattaching, fronted
        # subordinate inversion, dass/das and wenn/wann traps.
        for phrase in (
                "denn ich bin krank",
                "weil ich krank bin",
                "weil ich den Job haben möchte",
                "dass Sara dich heute Abend anruft",
                "Wenn es regnet, bleibe ich zu Hause",
                "Weil ich krank bin, bleibe ich zu Hause",
                "Wann kommst du?"):
            self.assertIn(phrase, content)
        by_slug = {e["slug"]: e for e in chapter["exercises"]}
        # Every conjunction is a correct answer somewhere.
        answers = []
        for exercise in chapter["exercises"]:
            payload = exercise["payload"]
            if "accepted" in payload:
                answers.extend(payload["accepted"])
            else:
                answers.append(
                    payload["options"][payload["correct_index"]])
        joined = " | ".join(answers)
        for form in ("aber", "denn", "oder", "und", "weil",
                     "dass", "Wenn", "haben möchte"):
            self.assertIn(form, joined)
        # Typed verb-final forms are the accepted answers.
        self.assertIn(
            "Ich bleibe zu Hause, weil ich müde bin",
            by_slug["a12-10-06"]["payload"]["accepted"])
        self.assertIn(
            "Ich weiß, dass Marco heute arbeiten muss",
            by_slug["a12-10-08"]["payload"]["accepted"])
        self.assertIn(
            "Wenn ich morgen Zeit habe, komme ich mit",
            by_slug["a12-10-10"]["payload"]["accepted"])
        self.assertIn(
            "Ich weiß, dass Sara dich heute Abend anruft",
            by_slug["a12-10-12"]["payload"]["accepted"])
        # The Marco error from the lesson 9 skit is corrected
        # in the explanation, not accepted.
        self.assertIn(
            "weil ich den Job haben möchte",
            by_slug["a12-10-11"]["explanation_it"])

    def test_a1_lesson_11_possessives_three_cases(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "accusativo-plurali-possessivi")
        content = chapter["content"]
        # Federico's restructure: possessives in the three
        # cases already taught, before nouns in complete
        # phrases; irregular plurals only at the end.  The old
        # generic accusative/plural repetition is gone.
        self.assertEqual(
            chapter["title_it"],
            "Possessivi: nominativo, accusativo e dativo")
        self.assertNotIn("cambia solo il maschile: der Tisch", content)
        self.assertLess(
            content.index("4. Dativo"),
            content.index("5. Solo alla fine: alcuni plurali irregolari"))
        # Complete populated paradigm tables for all three
        # cases: every stem, gender and plural, no empty cells.
        rich = lesson_rich.lesson_rich_html(content)
        self.assertGreaterEqual(rich.count("<table bordered striped>"), 5)
        self.assertNotIn("<td></td>", rich)
        for row in (
                "<tr><td>mein</td><td>mein</td><td>meine</td>"
                "<td>mein</td><td>meine</td></tr>",
                "<tr><td>euer</td><td>euren</td><td>eure</td>"
                "<td>euer</td><td>eure</td></tr>",
                "<tr><td>Ihr</td><td>Ihrem</td><td>Ihrer</td>"
                "<td>Ihrem</td><td>Ihren</td></tr>",
                "<tr><td>der Bruder</td><td>die Brüder</td>"
                "<td>fratello / fratelli</td></tr>"):
            self.assertIn(row, rich)
        # Taught in complete phrases, including owner-versus-
        # noun gender, euer stem drop, formal Ihr and dative
        # plural -n.
        for phrase in (
                "Marco sucht seine Tasche",
                "Sara ruft ihren Bruder an",
                "Ich gebe meiner Mutter mein Handy",
                "Meine Schwester hilft meinem Bruder",
                "mit eurem Lehrer",
                "mit meinen Freunden",
                "Sehen Sie Ihren Sohn heute?"):
            self.assertIn(phrase, content)
        # 12 lean exercises: every stem and every case is a
        # correct answer somewhere, options stay button-sized,
        # no long matching or true/false.
        self.assertEqual(len(chapter["exercises"]), 12)
        answers = []
        for exercise in chapter["exercises"]:
            payload = exercise["payload"]
            for option in payload.get("options", []):
                self.assertLessEqual(len(option), 30, exercise)
            if "accepted" in payload:
                answers.extend(payload["accepted"])
            else:
                answers.append(
                    payload["options"][payload["correct_index"]])
        joined = " | ".join(answers)
        for form in ("Mein", "seine", "ihren", "unserem",
                     "eurer", "Ihren", "deinen", "ihre",
                     "meiner Mutter", "meinem Bruder",
                     "Männer", "meinen Brüdern"):
            self.assertIn(form, joined)
        by_slug = {e["slug"]: e for e in chapter["exercises"]}
        # Formal Ihr differs from ihr only by capitalisation,
        # so the key is case-sensitive and the prompt says so.
        self.assertTrue(
            by_slug["a12-11-06"]["payload"]["case_sensitive"])
        self.assertIn("maiuscola", by_slug["a12-11-06"]["prompt"])

    def test_all_lessons_rich_tables_where_possible(self):
        # A1 lesson 3 is the reference shape: pre paradigms plus
        # header-plus-bullets pseudo-tables.  Every published
        # A1/A2/B1 lesson must render at least one native table,
        # including lessons with no <pre> in the seed (modals,
        # separable verbs, ...), and useful-words runs become
        # Tedesco/Italiano tables.
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        for level in ("A1", "A2", "B1"):
            for chapter in data["levels"][level]["chapters"]:
                rich = lesson_rich.lesson_rich_html(
                    chapter["content"])
                self.assertIn(
                    "<table bordered striped>", rich,
                    f"{level} {chapter['slug']}")
        a1 = {c["position"]: c
              for c in data["levels"]["A1"]["chapters"]}
        modal = lesson_rich.lesson_rich_html(a1[70]["content"])
        self.assertIn(
            "<tr><th>Persona</th><th>können</th>", modal)
        self.assertIn(
            "<tr><td>ich</td><td>kann</td><td>muss</td>", modal)
        self.assertIn(
            "<tr><th>Tedesco</th><th>Italiano</th></tr>", modal)
        self.assertIn(
            "<tr><td>können</td>"
            "<td>potere, essere capace</td></tr>", modal)
        # Example sentences stay prose lists, not tables.
        self.assertIn("<li><i>Ich kann heute nicht", modal)

    def test_all_lesson_tables_columns_populated(self):
        # Regression (A1 lesson 4): a table was created with
        # Articolo | Nominativo | Accusativo columns, but every
        # transformation sat in the Nominativo cell and the
        # Accusativo column rendered empty.  Audit every table
        # in every lesson: uniform cell count per row and no
        # empty cell anywhere.
        import re
        path = os.path.join(
            os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))),
            "db", "seeds", "lessons.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        total = 0
        for level in ("A1", "A2", "B1"):
            for chapter in data["levels"][level]["chapters"]:
                rich = lesson_rich.lesson_rich_html(
                    chapter["content"])
                for table in re.findall(
                        r"<table.*?</table>", rich, re.DOTALL):
                    total += 1
                    rows = [
                        re.findall(r"<t[hd]>(.*?)</t[hd]>", row)
                        for row in re.findall(
                            r"<tr>(.*?)</tr>", table, re.DOTALL)]
                    widths = {len(row) for row in rows}
                    self.assertEqual(
                        len(widths), 1,
                        f"{level} {chapter['slug']}: {rows}")
                    self.assertGreaterEqual(widths.pop(), 2)
                    for row in rows:
                        for cell in row:
                            self.assertTrue(
                                cell.strip(),
                                f"{level} {chapter['slug']}: {rows}")
        self.assertGreaterEqual(total, 80)

        # Lesson 4 specifically: der/ein/kein/mein land in the
        # Nominativo column, den/einen/keinen/meinen in the
        # Accusativo column.
        chapter = next(
            c for c in data["levels"]["A1"]["chapters"]
            if c["slug"] == "negazione-nicht-kein")
        rich = lesson_rich.lesson_rich_html(chapter["content"])
        self.assertIn(
            "<tr><th>Articolo</th><th>Nominativo</th>"
            "<th>Accusativo</th></tr>", rich)
        for row in (
                "<tr><td>determinativo (masch.)</td>"
                "<td>der</td><td>den</td></tr>",
                "<tr><td>indeterminativo (masch.)</td>"
                "<td>ein</td><td>einen</td></tr>",
                "<tr><td>kein (masch.)</td>"
                "<td>kein</td><td>keinen</td></tr>",
                "<tr><td>possessivo mein (masch.)</td>"
                "<td>mein</td><td>meinen</td></tr>",
                "<tr><td>determinativo (femm.)</td>"
                "<td>die</td><td>die</td></tr>"):
            self.assertIn(row, rich)

    def test_inconsistent_grid_never_empty_table_cells(self):
        # The converter must not pad/truncate a ragged grid
        # into a table with empty or shifted cells: it stays
        # preformatted (pre) or a prose list (bullets).
        rich = lesson_rich.lesson_rich_html(
            "<pre>Articolo  Nominativo  Accusativo\n"
            "determinativo  der → den, die → die</pre>")
        self.assertNotIn("<table", rich)
        self.assertIn("<pre>", rich)
        rich = lesson_rich.lesson_rich_html(
            "<b>Articolo</b> · <b>Nominativo</b> · "
            "<b>Accusativo</b>\n"
            "• <b>determinativo</b>: der → den, die → die\n"
            "• <b>kein</b>: kein → keinen, keine → keine")
        self.assertNotIn("<table", rich)
        self.assertNotIn("<td></td>", rich)

    def test_open_chapter_without_pre_still_rich(self):
        # Regression: gating rich delivery on "<pre>" sent
        # lessons whose stored content predated the table seed
        # (and every pseudo-table lesson) as old bullet text.
        content = (
            "📚 <b>Lezione A1 — Modali</b>\n\n"
            "<b>Persona</b> · <b>können</b> · <b>müssen</b>\n"
            "• <b>ich</b>: kann · muss\n"
            "• <b>du</b>: kannst · musst\n"
            "• <b>er/sie/es</b>: kann · muss")
        chapter = {**CHAPTER, "content": content}
        storage = FakeLessonStorage(chapters=[chapter])
        bot = MagicMock()
        self.assertTrue(lh.open_chapter(bot, storage, 123, 5))
        bot.send_message.assert_not_called()
        bot.send_rich_message.assert_called_once()

    def test_open_chapter_rich_payload_and_fallback(self):
        content = (
            "📚 <b>Lezione A1 — Dativo</b>\n\n"
            "<pre>Nominativo     Dativo\n"
            "der (masch.)   dem</pre>")
        chapter = {**CHAPTER, "content": content}
        storage = FakeLessonStorage(chapters=[chapter])
        bot = MagicMock()
        self.assertTrue(lh.open_chapter(bot, storage, 123, 5))
        bot.send_message.assert_not_called()
        args = bot.send_rich_message.call_args.args
        kwargs = bot.send_rich_message.call_args.kwargs
        self.assertEqual(args[0], 123)
        rich = getattr(args[1], "html", None)
        if not isinstance(rich, str):
            rich = lesson_rich.InputRichMessage.call_args.kwargs["html"]
        self.assertIn("<table bordered striped>", rich)
        self.assertIn("<td>dem</td>", rich)
        self.assertIsNotNone(kwargs["reply_markup"])

        # Definite rejection: classic HTML chunks, same buttons.
        bot = MagicMock()
        rejected = Exception("Bad Request: rich message unsupported")
        rejected.error_code = 400
        bot.send_rich_message.side_effect = rejected
        with self.assertLogs("services.lesson_rich", level="WARNING"):
            self.assertTrue(lh.open_chapter(bot, storage, 123, 5))
        bot.send_message.assert_called_once()
        self.assertEqual(
            bot.send_message.call_args.kwargs["parse_mode"], "HTML")
        self.assertIn("<pre>", bot.send_message.call_args.args[1])

        # Unknown failure: no classic duplicate of a lesson
        # Telegram may already have accepted.
        bot = MagicMock()
        bot.send_rich_message.side_effect = RuntimeError("timeout")
        with self.assertRaises(RuntimeError):
            lh.open_chapter(bot, storage, 123, 5)
        bot.send_message.assert_not_called()

    def test_seed_loader_binds_are_not_oracle_reserved(self):
        # Regression: the level bind was named after the LEVEL
        # reserved word, which Oracle rejects as a bind name
        # (ORA-01745). Run every loader statement (including
        # --unpublish-missing) against a recording fake and
        # check placeholders against the bind dicts.
        import importlib.util
        import re

        root = os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "seed_lessons", os.path.join(root, "db", "seed_lessons.py"))
        loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loader)
        with open(os.path.join(
                root, "db", "seeds", "lessons.json"),
                encoding="utf-8") as fh:
            data = json.load(fh)

        calls = []

        class FakeCursor:
            def execute(self, sql, binds=None):
                self.sql = sql
                calls.append((sql, dict(binds or {})))

            def fetchone(self):
                if "SELECT chapter_id FROM" in self.sql:
                    return (5,)
                return None  # chapter not seeded yet

            def fetchall(self):
                # One chapter absent from the seed, so the
                # park/unpublish-missing update also runs.
                return [(99, "A2", "capitolo-rimosso")]

        class FakeConn:
            def cursor(self):
                return FakeCursor()

            def commit(self):
                pass

        chapters, exercises = loader.apply_seed(
            FakeConn(), data, unpublish_missing=True)
        self.assertGreater(chapters, 0)
        self.assertGreater(exercises, 0)
        self.assertTrue(calls)
        # Oracle reserved words that must never be bind names.
        reserved = {
            "level", "user", "date", "order", "group", "table",
            "select", "from", "where", "rowid", "rownum",
            "sysdate", "dual", "connect", "start", "prior",
        }
        seen = set()
        for sql, binds in calls:
            placeholders = set(re.findall(
                r":([a-z_][a-z0-9_]*)", sql))
            seen |= placeholders
            self.assertEqual(
                placeholders, set(binds),
                f"binds do not match placeholders in: {sql}")
            self.assertFalse(
                placeholders & reserved,
                f"reserved bind name in: {sql}")
        self.assertIn("lvl", seen)
        self.assertNotIn("level", seen)

    def test_unpublish_missing_parks_before_upsert(self):
        # Regression: UQ_LCH_LEVEL_POS ignores is_published, so a
        # new chapter reusing a removed placeholder's position
        # collided when unpublish ran after the upserts. Missing
        # chapters must be parked (unpublished, position moved to
        # 100000 + chapter_id) before the first chapter MERGE.
        # The parked position must stay > 0: ck_lch_position
        # CHECK (position > 0) rejects a negative park value.
        import importlib.util

        root = os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "seed_lessons", os.path.join(root, "db", "seed_lessons.py"))
        loader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loader)
        data = {"levels": {"A1": {"chapters": [{
            "slug": "nuovo", "position": 10,
            "title_it": "Nuovo", "content": "x", "exercises": [],
        }]}}}
        calls = []

        class FakeCursor:
            def execute(self, sql, binds=None):
                self.sql = sql
                calls.append((sql, dict(binds or {})))

            def fetchone(self):
                if "SELECT chapter_id FROM" in self.sql:
                    return (7,)
                return None

            def fetchall(self):
                # Placeholder at A1 position 10, absent from seed.
                return [(42, "A1", "placeholder"),
                        (7, "A1", "nuovo")]

        class FakeConn:
            def cursor(self):
                return FakeCursor()

            def commit(self):
                pass

        loader.apply_seed(FakeConn(), data, unpublish_missing=True)
        park = [i for i, (sql, _) in enumerate(calls)
                if "position = :parked" in sql]
        merges = [i for i, (sql, _) in enumerate(calls)
                  if "MERGE INTO lesson_chapters" in sql]
        self.assertEqual(len(park), 1)  # kept chapter untouched
        self.assertTrue(merges)
        self.assertLess(park[0], merges[0])
        self.assertEqual(calls[park[0]][1],
                         {"parked": 100042, "chapter_id": 42})
        self.assertGreater(calls[park[0]][1]["parked"], 0)
        self.assertIn("is_published = 0", calls[park[0]][0])


class TestHandlerFlow(unittest.TestCase):
    def setUp(self):
        self.bot = MagicMock()
        self.storage = FakeLessonStorage()

    def test_list_green_check_and_gap_order(self):
        self.assertTrue(lh.send_lesson_list(
            self.bot, self.storage, 123))
        rows = lh.chapter_list_rows(
            self.storage.list_lesson_chapters(123, "A2"))
        labels = [row[0][0] for row in rows]
        self.assertTrue(labels[0].startswith("✅"))
        # Inserted chapter at position 25 sorts between 10 and 30.
        self.assertIn("Dativo inserito", labels[1])
        self.assertIn("Modali", labels[2])

    def test_unavailable_visible(self):
        storage = MagicMock()
        storage.get_user_level.return_value = "A2"
        storage.list_lesson_chapters.side_effect = \
            LessonsUnavailableError()
        self.assertFalse(lh.send_lesson_list(self.bot, storage, 123))
        self.assertIn("non sono ancora disponibili",
                      _sent_texts(self.bot)[0])

    def _run_to_end(self, answers):
        """answers: list of correct_bool per question."""
        lh.handle_lesson_callback(
            self.bot, _call("lesson:start:5"), self.storage)
        session = self.storage.get_active_lesson_session(123)
        sid = session["session_id"]
        # Q1 multiple choice: find display index of correct/wrong.
        order = engine.shuffled_indices(sid, 1, 2)
        correct_display = order.index(0)
        display = correct_display if answers[0] else 1 - correct_display
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:ans:{sid}:1:{display}"),
            self.storage)
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:next:{sid}"), self.storage)
        # Q2 fill blank typed.
        self.assertTrue(lh.handle_lesson_text_answer(
            self.bot, self.storage, 123,
            "sind" if answers[1] else "sein"))
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:next:{sid}"), self.storage)
        # Q3 translation typed as a message, no word clicks.
        self.assertTrue(lh.handle_lesson_text_answer(
            self.bot, self.storage, 123,
            "Ich gehe heute" if answers[2] else "Heute gehe ich"))
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:next:{sid}"), self.storage)
        return sid

    def test_all_correct_completes(self):
        self._run_to_end([True, True, True])
        self.assertTrue(
            self.storage.progress[(123, 5)]["completed"])
        self.assertTrue(any(
            "Capitolo completato" in t for t in _sent_texts(self.bot)))

    def test_wrong_offers_redo_and_restarts(self):
        self._run_to_end([True, False, True])
        self.assertFalse(
            self.storage.progress[(123, 5)]["completed"])
        self.assertTrue(any(
            "tutti corretti" in t for t in _sent_texts(self.bot)))
        # Redo starts a fresh session from zero.
        lh.handle_lesson_callback(
            self.bot, _call("lesson:redo:5"), self.storage)
        session = self.storage.get_active_lesson_session(123)
        self.assertEqual(session["current_idx"], 0)
        self.assertEqual(session["correct_count"], 0)

    def test_stale_callback_toast(self):
        lh.handle_lesson_callback(
            self.bot, _call("lesson:ans:999:1:0"), self.storage)
        self.bot.answer_callback_query.assert_called()
        self.assertIn("Sessione scaduta",
                      self.bot.answer_callback_query.call_args.kwargs
                      .get("text", ""))

    def test_start_exercises_keeps_lesson_message_visible(self):
        # The Exercises button sits on the lesson message
        # (message_id 7 in _call): starting must send a new
        # exercise message below, never edit the lesson away.
        lh.handle_lesson_callback(
            self.bot, _call("lesson:start:5"), self.storage)
        self.bot.edit_message_text.assert_not_called()
        sent = [c.args[1] for c in
                self.bot.send_message.call_args_list]
        self.assertTrue(any("Esercizio 1/3" in t for t in sent))

    def test_exercise_history_stays_reviewable(self):
        # Answered exercise + feedback are permanent messages:
        # answering, advancing and finishing never edit them.
        lh.handle_lesson_callback(
            self.bot, _call("lesson:start:5"), self.storage)
        sid = self.storage.get_active_lesson_session(123)[
            "session_id"]
        order = engine.shuffled_indices(sid, 1, 2)
        lh.handle_lesson_callback(
            self.bot,
            _call(f"lesson:ans:{sid}:1:{order.index(0)}"),
            self.storage)
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:next:{sid}"), self.storage)
        # Typed answer: feedback is a new message too.
        self.assertTrue(lh.handle_lesson_text_answer(
            self.bot, self.storage, 123, "sind"))
        lh.handle_lesson_callback(
            self.bot, _call(f"lesson:next:{sid}"), self.storage)
        self.bot.edit_message_text.assert_not_called()
        sent = [c.args[1] for c in
                self.bot.send_message.call_args_list]
        self.assertTrue(any("Esercizio 1/3" in t for t in sent))
        self.assertTrue(any("Corretto" in t for t in sent))
        self.assertTrue(any("Esercizio 2/3" in t for t in sent))
        self.assertTrue(any("Esercizio 3/3" in t for t in sent))

    def test_chapter_view_has_exercises_button(self):
        lh.open_chapter(self.bot, self.storage, 123, 5)
        markup = self.bot.send_rich_message.call_args.kwargs["reply_markup"]
        self.assertIsNotNone(markup)


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.rowcount = 0

    def close(self):
        pass

    def var(self, _type):
        outer = self

        class Var:
            def getvalue(self):
                return [outer.db["new_session_id"]]
        return Var()

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def execute(self, sql, params=None):
        p = params or {}
        s = " ".join(sql.upper().split())
        self.db["sql"].append(s)
        self.rows = []
        self.rowcount = 1
        if self.db.get("missing"):
            raise RuntimeError("ORA-00942: table or view does not exist")
        if s.startswith("SELECT C.CHAPTER_ID"):
            self.rows = [(5, "perfekt", 10, "Perfekt", object(), 6),
                         (6, "dativo", 20, "Dativo", None, 1)]
        elif s.startswith("SELECT EXERCISE_ID, SLUG"):
            self.rows = self.db.get("exercise_rows", [])
        elif s.startswith("SELECT SESSION_ID, CHAT_ID"):
            self.rows = [self.db["session_row"]]
        elif "RETURNING SESSION_ID" in s:
            self.db["new_session_id"] = 42
        elif s.startswith("SELECT CONTENT_VERSION"):
            self.rows = [(3,)]
        elif s.startswith("SELECT ATTEMPTS, COMPLETED_AT"):
            self.rows = [(1, object())]
        elif s.startswith("UPDATE LESSON_ATTEMPT_SESSIONS SET CURRENT_IDX"):
            self.rowcount = self.db.get("advance_rowcount", 1)


class _FakeConn:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return _FakeCursor(self.db)

    def commit(self):
        self.db["commits"] = self.db.get("commits", 0) + 1

    def rollback(self):
        pass


class _FakePool:
    def __init__(self, db):
        self.db = db

    def acquire(self):
        return _FakeConn(self.db)

    def release(self, conn):
        pass


class TestOracleLessons(unittest.TestCase):
    def _storage(self, db):
        return OracleStorage(
            user="u", password="p", dsn="d",
            pool_factory=lambda: _FakePool(db))

    def test_list_chapters_completed_flag(self):
        db = {"sql": []}
        chapters = self._storage(db).list_lesson_chapters(123, "a2")
        self.assertTrue(chapters[0]["completed"])
        self.assertFalse(chapters[1]["completed"])
        self.assertIn("ORDER BY C.POSITION", db["sql"][0])

    def test_is_json_columns_arrive_decoded(self):
        # Regression (live 2026-12-17): python-oracledb >= 2.0
        # fetches CLOB ... IS JSON columns already decoded, so
        # payload arrives as dict and exercise_ids as list.
        # _text() stringified them to a Python repr and every
        # exercise failed validation ("non è valido").
        payload = {
            "correct_index": 0,
            "feedback_wrong": [
                "",
                "«haben» è l'ausiliare più comune, ma con i "
                "verbi di movimento come «gehen» si usa «sein».",
                "«war» è il Präteritum di «sein»; qui serve il "
                "presente «bin» con il participio «gegangen».",
                "«werde» forma il futuro; «gestern» chiede il "
                "Perfekt.",
            ],
            "options": ["bin", "habe", "war", "werde"],
        }
        db = {"sql": [], "exercise_rows": [(
            11, "mc-gegangen", 10, "multiple_choice",
            "Completa: Gestern ___ ich ins Kino gegangen.",
            payload, "«gehen» è movimento: ich bin gegangen.",
        )], "session_row": (
            42, 123, 5, "active", [11, 12, 13], 0, 0, None)}
        storage = self._storage(db)
        exercises = storage.list_lesson_exercises(5)
        parsed = engine.parse_payload(exercises[0])
        self.assertEqual(parsed["options"],
                         ["bin", "habe", "war", "werde"])
        self.assertEqual(parsed["correct_index"], 0)
        session = storage.get_lesson_session(123, 42)
        self.assertEqual(session["exercise_ids"], [11, 12, 13])

    def test_malformed_payload_text_stays_visible_error(self):
        db = {"sql": [], "exercise_rows": [(
            11, "broken", 10, "multiple_choice", "Prompt?",
            "{not json", None,
        )]}
        exercises = self._storage(db).list_lesson_exercises(5)
        with self.assertRaises(engine.LessonPayloadError):
            engine.parse_payload(exercises[0])

    def test_missing_table_unavailable(self):
        db = {"sql": [], "missing": True}
        with self.assertRaises(LessonsUnavailableError):
            self._storage(db).list_lesson_chapters(123, "A2")

    def test_start_and_advance_and_finish(self):
        db = {"sql": [], "session_row": (
            42, 123, 5, "active", "[1,2]", 2, 2, None)}
        storage = self._storage(db)
        # ensure_user inside start would query users; stub it.
        storage.ensure_user = lambda cid: False
        self.assertEqual(
            storage.start_lesson_session(123, 5, [1, 2]), 42)
        self.assertTrue(storage.advance_lesson_session(42, 1, 1))
        result = storage.finish_lesson_session(123, 42)
        self.assertEqual(result["correct"], 2)
        self.assertTrue(result["completed"])
        joined = " ".join(db["sql"])
        self.assertIn("MERGE INTO USER_CHAPTER_PROGRESS", joined)
        self.assertIn("CURRENT_IDX = :EXPECTED_IDX", joined)


if __name__ == "__main__":
    unittest.main()
