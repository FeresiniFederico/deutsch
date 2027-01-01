"""Traduzione exercise: lesson titles + rotating theme.

Redesign (Federico, 2026-12-29): no word-list constraint --
mandatory sampled words produced incoherent word salad. The
prompt carries the lesson titles of the user's level, two
of them drawn at random per generation as the strong-review
focus, and one of 20 themes (daily rotation, random on
demand). Every noun,
verb and adjective still carries its German equivalent in
parentheses; Italian + gloss validation with one retry.
"""
import json
import os
import random
import sys
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest

from prompts import Prompts
from services.exercise_text import (
    has_enough_german_glosses,
    is_probably_german,
    parse_exercise_reply,
)
from services.exercise_themes import (
    EXERCISE_THEMES, random_theme, theme_for_date,
)

CONTEXT = "\n".join(
    f"das Wort{i} = la parola{i}" for i in range(100)
)
GERMAN_TEXT = (
    "Gestern bin ich auf den Markt gegangen und habe Brot "
    "gekauft, weil es frisch war und die Sonne geschienen hat."
)
ITALIAN_TEXT = (
    "Ieri sono (sein) andato (gehen) al mercato (der Markt) "
    "e ho (haben) comprato (kaufen) il pane (das Brot) "
    "perché era (sein) fresco (frisch) e il sole (die Sonne) "
    "splendeva (scheinen) sulla piazza (der Platz)."
)
# The 2026-12-21 regression shape: Italian, but only a few
# words carry their German equivalent.
SPARSE_TEXT = (
    "Ieri sono andato al mercato e ho comprato il pane "
    "perché era fresco e il sole splendeva (scheinen) "
    "sulla piazza."
)


TITLES = ["Il dativo e le preposizioni di luogo",
          "Verbi modali: posso, devo, voglio"]


class TestThemesAndPrompt(unittest.TestCase):
    def test_twenty_diverse_themes_daily_rotation(self):
        self.assertEqual(len(EXERCISE_THEMES), 20)
        self.assertEqual(len(set(EXERCISE_THEMES)), 20)
        # Deterministic by date, advances next day, cycles 20.
        self.assertEqual(theme_for_date("2026-12-29"),
                         theme_for_date("2026-12-29"))
        self.assertNotEqual(theme_for_date("2026-12-29"),
                            theme_for_date("2026-12-30"))
        self.assertEqual(theme_for_date("2026-12-29"),
                         theme_for_date("2027-01-18"))
        self.assertIn(random_theme(random.Random(1)),
                      EXERCISE_THEMES)
        # Broad, generic themes (Federico, 2026-12-29), not
        # scripted specific settings.
        self.assertIn("un evento storico", EXERCISE_THEMES)
        self.assertIn(
            "una discussione su un tema di attualità",
            EXERCISE_THEMES)
        self.assertNotIn("fare la spesa al mercato",
                         EXERCISE_THEMES)

    def test_prompt_has_titles_theme_no_word_constraint(self):
        prompt = Prompts.daily_exercise(
            TITLES, theme="un evento storico", level="A2")
        for t in TITLES:
            self.assertIn(t, prompt)
        self.assertIn("un evento storico", prompt)
        self.assertIn("tema ampio e generico", prompt)
        self.assertIn("Temi affrontati nelle lezioni", prompt)
        self.assertIn("<titoli_lezioni>", prompt)
        # Word constraint removed, not inverted into a ban.
        self.assertNotIn("parole_da_usare", prompt)
        self.assertNotIn("almeno 8", prompt)
        self.assertNotIn("used_words", prompt)
        self.assertNotIn("non usare", prompt.lower())

    def test_prompt_focuses_on_two_random_lesson_rules(self):
        titles = TITLES + [
            "Verbi separabili",
            "Preposizioni di tempo",
        ]
        prompt = Prompts.daily_exercise(
            titles, theme="sport", level="A2",
            focus_lesson_titles=TITLES)
        for t in titles:
            self.assertIn(t, prompt)
        focus = prompt.split("<regole_focus>")[1].split(
            "</regole_focus>")[0]
        for t in TITLES:
            self.assertIn(t, focus)
        self.assertNotIn("Verbi separabili", focus)
        self.assertIn("ripassare forte", prompt)
        self.assertIn(
            "almeno tre esempi naturali per", prompt)
        self.assertIn("ciascuna regola focus", prompt)
        self.assertIn("solo contesto e supporto", prompt)
        self.assertIn("senza frasi forzate", prompt)

    def test_prompt_without_focus_has_no_focus_section(self):
        prompt = Prompts.daily_exercise(
            TITLES, theme="sport", level="A2")
        self.assertNotIn("<regole_focus>", prompt)

    def test_prompt_is_structured_italian_json(self):
        prompt = Prompts.daily_exercise(
            TITLES, theme="il mercato", level="B1")
        self.assertIn("*** Compito ***", prompt)
        self.assertIn("IN ITALIANO", prompt)
        self.assertIn("NON in tedesco", prompt)
        self.assertIn('"italian_text"', prompt)
        self.assertIn('"scenario"', prompt)
        self.assertIn("SOLO con un oggetto JSON", prompt)
        self.assertIn("certificazione di livello B1", prompt)
        self.assertIn("studente di livello B1", prompt)

    def test_prompt_coherence_contract(self):
        prompt = Prompts.daily_exercise(
            TITLES, theme="il mercato", level="A2")
        self.assertIn("UNA sola situazione", prompt)
        self.assertIn("stesse", prompt)
        self.assertIn("senza salti di", prompt)
        self.assertIn("Controllo finale di coerenza", prompt)

    def test_prompt_glosses_every_noun_verb_adjective(self):
        prompt = Prompts.daily_exercise(
            TITLES, theme="il mercato", level="B1")
        self.assertIn("dopo OGNI sostantivo, OGNI verbo e OGNI", prompt)
        self.assertIn("Non c'è un", prompt)
        self.assertIn("numero massimo di equivalenti", prompt)
        self.assertNotIn("al massimo 5", prompt)
        self.assertIn("nominativo singolare", prompt)
        self.assertIn("Verbi: infinito, mai coniugato", prompt)
        self.assertIn("Aggettivi: forma base", prompt)
        self.assertIn("mercato (der Markt)", prompt)
        self.assertIn("volevamo (wollen)", prompt)
        self.assertIn("fresco (frisch)", prompt)
        self.assertIn("vecchie (alt)", prompt)


class TestReplyValidation(unittest.TestCase):
    def test_parses_json_reply(self):
        reply = json.dumps({
            "italian_text": ITALIAN_TEXT,
            "used_words": ["der Markt"],
        })
        self.assertEqual(parse_exercise_reply(reply), ITALIAN_TEXT)

    def test_plain_italian_reply_still_accepted(self):
        self.assertEqual(
            parse_exercise_reply(ITALIAN_TEXT), ITALIAN_TEXT)

    def test_json_without_text_is_empty(self):
        self.assertEqual(parse_exercise_reply('{"used_words": []}'), "")
        self.assertEqual(parse_exercise_reply(""), "")

    def test_german_detected_italian_not(self):
        self.assertTrue(is_probably_german(GERMAN_TEXT))
        self.assertFalse(is_probably_german(ITALIAN_TEXT))
        # Parenthetical German equivalents are allowed.
        self.assertFalse(is_probably_german(
            ITALIAN_TEXT + " (der Markt, das Brot, die Sonne)"))

    def test_gloss_density(self):
        self.assertTrue(has_enough_german_glosses(ITALIAN_TEXT))
        self.assertFalse(has_enough_german_glosses(SPARSE_TEXT))
        self.assertFalse(has_enough_german_glosses(""))
        self.assertFalse(has_enough_german_glosses(
            "Il cane dorme nella casa grande."))


class TestFocusSelection(unittest.TestCase):
    def test_selects_two_distinct_titles_at_random(self):
        import bot as bot_module

        titles = TITLES + [
            "Verbi separabili",
            "Preposizioni di tempo",
            TITLES[0],
        ]
        selected = bot_module._select_focus_lesson_titles(
            titles, rng=random.Random(7))
        self.assertEqual(len(selected), 2)
        self.assertEqual(len(set(selected)), 2)
        self.assertTrue(set(selected) <= set(titles))
        self.assertEqual(
            bot_module._select_focus_lesson_titles(
                TITLES, rng=random.Random(7)),
            TITLES)
        self.assertEqual(
            bot_module._select_focus_lesson_titles([]), [])


class TestGenerationRetry(unittest.TestCase):
    def _generate(self, replies):
        import bot as bot_module

        storage = MagicMock()
        storage.get_user_level.return_value = "B1"
        storage.list_lesson_chapters.return_value = [
            {"title_it": t} for t in TITLES]
        gemini = MagicMock()
        gemini.generate_content.side_effect = replies
        with patch.object(bot_module, "storage_service", storage), \
                patch.object(bot_module, "gemini_service", gemini), \
                patch.object(
                    bot_module, "_select_focus_lesson_titles",
                    return_value=TITLES) as select_focus:
            content = bot_module.generate_daily_content(
                123, today_str="2026-12-20", include_word=False)
        gemini.select_focus = select_focus
        return content, gemini

    def test_german_reply_retried_once_then_italian(self):
        content, gemini = self._generate([
            json.dumps({"italian_text": GERMAN_TEXT,
                        "used_words": []}),
            json.dumps({"italian_text": ITALIAN_TEXT,
                        "used_words": []}),
        ])
        self.assertEqual(content.exercise_text, ITALIAN_TEXT)
        self.assertEqual(gemini.generate_content.call_count, 2)
        retry_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("ATTENZIONE", retry_prompt)
        self.assertIn("IN ITALIANO", retry_prompt)
        # One random draw per generation, reused on retry.
        gemini.select_focus.assert_called_once_with(TITLES)
        self.assertIn("<regole_focus>", retry_prompt)

    def test_sparse_glosses_retried_once_then_glossed(self):
        content, gemini = self._generate([
            json.dumps({"italian_text": SPARSE_TEXT,
                        "used_words": []}),
            json.dumps({"italian_text": ITALIAN_TEXT,
                        "used_words": []}),
        ])
        self.assertEqual(content.exercise_text, ITALIAN_TEXT)
        self.assertEqual(gemini.generate_content.call_count, 2)
        retry_prompt = gemini.generate_content.call_args_list[1].args[0]
        self.assertIn("mancavano quasi tutti gli equivalenti",
                      retry_prompt)
        self.assertIn("OGNI sostantivo", retry_prompt)

    def test_two_sparse_replies_raise(self):
        with self.assertRaises(ValueError):
            self._generate([
                json.dumps({"italian_text": SPARSE_TEXT,
                            "used_words": []}),
                json.dumps({"italian_text": SPARSE_TEXT,
                            "used_words": []}),
            ])

    def test_prompt_sent_has_titles_and_daily_theme(self):
        _content, gemini = self._generate([
            json.dumps({"italian_text": ITALIAN_TEXT}),
        ])
        prompt = gemini.generate_content.call_args.args[0]
        for t in TITLES:
            self.assertIn(t, prompt)
        self.assertIn(theme_for_date("2026-12-20"), prompt)
        self.assertIn("<regole_focus>", prompt)
        self.assertNotIn("parole_da_usare", prompt)

    def test_two_german_replies_raise(self):
        with self.assertRaises(ValueError):
            self._generate([
                json.dumps({"italian_text": GERMAN_TEXT,
                            "used_words": []}),
                json.dumps({"italian_text": GERMAN_TEXT,
                            "used_words": []}),
            ])


if __name__ == "__main__":
    unittest.main()
