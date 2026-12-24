"""
Tests for conversation mode ("conversation" / "stop").

Covers the 7-message history cap, start / reply / stop flow
with mocked Gemini + TTS + Telegram, message routing in and
out of the mode. Everything is
mocked.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

import unittest
from unittest.mock import MagicMock, patch

from handlers.conversation import (
    format_hidden_sentence,
    handle_conversation_reply,
    parse_gemini_json,
    start_conversation,
    stop_conversation,
)
from services.storage import CONVERSATION_STATUS


class FakeStorage:
    """In-memory conversation state, honouring the 7-message cap."""

    def __init__(self, status="", history=None, context="Wortschatz A2"):
        self.status = status
        self.history = list(history or [])
        self.context = context

    def get_context(self):
        return self.context

    def get_conversation_status(self, chat_id):
        return self.status

    def set_conversation_status(self, chat_id, status):
        self.status = status

    def get_conversation_history(self, chat_id):
        from services.storage import trim_conversation_history
        return trim_conversation_history(self.history)

    def set_conversation_history(self, chat_id, messages):
        from services.storage import trim_conversation_history
        self.history = trim_conversation_history(messages)


def gemini_returning(*payloads):
    gemini = MagicMock()
    gemini.generate_content.side_effect = list(payloads)
    return gemini


START_JSON = json.dumps({
    "scenario_intro_it": "Sei in un caffè a Zurigo. Lena, la barista, ti saluta.",
    "person_name": "Lena",
    "person_role_it": "la barista",
    "first_sentence_de": "Guten Morgen! Was darf es sein?",
    "first_sentence_it": "Buongiorno! Cosa desidera?",
})

REPLY_JSON = json.dumps({
    "correction_it": "<b>Correzione:</b> si dice <i>Ich möchte einen Kaffee</i>.",
    "next_sentence_de": "Gern! Mit Milch oder ohne?",
    "next_sentence_it": "Volentieri! Con latte o senza?",
})


class TestParseAndFormat(unittest.TestCase):
    def test_parse_plain_and_fenced_json(self):
        self.assertEqual(parse_gemini_json('{"a": 1}'), {"a": 1})
        self.assertEqual(parse_gemini_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_gemini_json('Ecco: {"a": 1} fine'), {"a": 1})
        self.assertIsNone(parse_gemini_json("nessun json"))
        self.assertIsNone(parse_gemini_json(""))

    def test_hidden_sentence_uses_spoiler_and_escapes(self):
        text = format_hidden_sentence("Wie geht's <dir>?", "Come stai?")
        self.assertIn("<tg-spoiler>", text)
        self.assertIn("&lt;dir&gt;?", text)
        self.assertIn("Come stai?", text)


class TestStartStop(unittest.TestCase):
    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    def test_start_sets_status_intro_audio_and_history(self, _tts):
        bot, storage = MagicMock(), FakeStorage()
        start_conversation(bot, 123, storage, gemini_returning(START_JSON))

        self.assertEqual(storage.status, CONVERSATION_STATUS)
        intro = bot.send_message.call_args[0][1]
        self.assertIn("Lena", intro)
        self.assertIn("stop", intro)
        # First sentence as audio, written version hidden in caption.
        bot.send_audio.assert_called_once()
        caption = bot.send_audio.call_args.kwargs["caption"]
        self.assertIn("<tg-spoiler>", caption)
        self.assertIn("Guten Morgen! Was darf es sein?", caption)
        self.assertIn("Buongiorno! Cosa desidera?", caption)
        for call in (bot.send_message.call_args, bot.send_audio.call_args):
            self.assertIsNotNone(call.kwargs["reply_markup"])
        self.assertEqual([m["role"] for m in storage.history], ["scenario", "assistant"])
        self.assertIn("Lena", storage.history[0]["text"])

    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    def test_restart_resets_history(self, _tts):
        bot = MagicMock()
        storage = FakeStorage(
            status=CONVERSATION_STATUS,
            history=[{"role": "user", "text": "vecchia conversazione"}],
        )
        start_conversation(bot, 123, storage, gemini_returning(START_JSON))
        self.assertNotIn("vecchia", json.dumps(storage.history))
        self.assertEqual(storage.status, CONVERSATION_STATUS)

    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    def test_start_falls_back_when_gemini_json_unparseable(self, _tts):
        bot, storage = MagicMock(), FakeStorage()
        start_conversation(bot, 123, storage, gemini_returning("testo libero"))
        self.assertEqual(storage.status, CONVERSATION_STATUS)
        bot.send_audio.assert_called_once()

    def test_start_failure_does_not_leave_chat_in_mode(self):
        bot, storage = MagicMock(), FakeStorage()
        gemini = MagicMock()
        gemini.generate_content.side_effect = RuntimeError("boom")
        start_conversation(bot, 123, storage, gemini)
        self.assertEqual(storage.status, "")
        self.assertEqual(storage.history, [])

    def test_stop_inside_and_outside_mode(self):
        bot = MagicMock()
        storage = FakeStorage(status=CONVERSATION_STATUS, history=[{"role": "user", "text": "x"}])
        self.assertTrue(stop_conversation(bot, 123, storage))
        self.assertIsNotNone(bot.send_message.call_args.kwargs["reply_markup"])
        self.assertEqual(storage.status, "")
        self.assertEqual(storage.history, [])

        bot2, storage2 = MagicMock(), FakeStorage()
        self.assertFalse(stop_conversation(bot2, 123, storage2))
        self.assertIn("Nessuna conversazione attiva", bot2.send_message.call_args[0][1])


class TestConversationKeyboardPinned(unittest.TestCase):
    """Conversation keyboard for the whole conversation.

    Every bot message in conversation mode re-sends the
    conversation keyboard (⏹ Chiudi conversazione / 💡 Aiuto);
    stopping restores the 8 home buttons. Labels covered in
    test_telegram_ux.
    """

    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    @patch("handlers.conversation.conversation_keyboard", return_value="CONV_KB")
    @patch("handlers.conversation.keyboard_for", return_value="HOME_KB")
    def test_keyboard_swaps_in_and_out(self, _home, _conv, _tts):
        bot, storage = MagicMock(), FakeStorage()
        start_conversation(bot, 123, storage, gemini_returning(START_JSON))
        self.assertEqual(
            bot.send_message.call_args.kwargs["reply_markup"], "CONV_KB")
        self.assertEqual(
            bot.send_audio.call_args.kwargs["reply_markup"], "CONV_KB")

        bot.reset_mock()
        handle_conversation_reply(
            bot, 123, "Ich möchte ein Kaffee", storage,
            gemini_returning(REPLY_JSON))
        self.assertEqual(
            bot.send_message.call_args.kwargs["reply_markup"], "CONV_KB")
        self.assertEqual(
            bot.send_audio.call_args.kwargs["reply_markup"], "CONV_KB")

        bot.reset_mock()
        self.assertTrue(stop_conversation(bot, 123, storage))
        # Exit message restores the home buttons, last.
        markups = [
            c.kwargs.get("reply_markup")
            for c in bot.send_message.call_args_list
        ]
        self.assertEqual(markups[-1], "HOME_KB")


class TestReply(unittest.TestCase):
    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    def test_reply_correction_then_audio_and_history_appended(self, _tts):
        bot = MagicMock()
        storage = FakeStorage(
            status=CONVERSATION_STATUS,
            history=[
                {"role": "scenario", "text": "Caffè, Lena la barista"},
                {"role": "assistant", "text": "Was darf es sein?", "text_it": "Cosa desidera?"},
            ],
        )
        gemini = gemini_returning(REPLY_JSON)
        handle_conversation_reply(bot, 123, "Ich möchte ein Kaffee", storage, gemini)

        correction = bot.send_message.call_args[0][1]
        self.assertIn("Ich möchte einen Kaffee", correction)
        for call in (bot.send_message.call_args, bot.send_audio.call_args):
            self.assertIsNotNone(call.kwargs["reply_markup"])
        bot.send_audio.assert_called_once()
        caption = bot.send_audio.call_args.kwargs["caption"]
        self.assertIn("Mit Milch oder ohne?", caption)
        self.assertIn("<tg-spoiler>", caption)
        self.assertEqual(storage.history[-2], {"role": "user", "text": "Ich möchte ein Kaffee"})
        self.assertEqual(storage.history[-1]["role"], "assistant")
        # History is passed to Gemini for continuity.
        prompt = gemini.generate_content.call_args[0][0]
        self.assertIn("Lena", prompt)
        self.assertIn("Ich möchte ein Kaffee", prompt)

    @patch("handlers.conversation.create_audio_buffer", return_value=MagicMock())
    def test_history_never_exceeds_7_messages(self, _tts):
        bot = MagicMock()
        storage = FakeStorage(
            status=CONVERSATION_STATUS,
            history=[{"role": "user", "text": f"m{i}"} for i in range(7)],
        )
        handle_conversation_reply(bot, 123, "nuova", storage, gemini_returning(REPLY_JSON))
        self.assertEqual(len(storage.history), 7)
        self.assertEqual(storage.history[-1]["text"], "Gern! Mit Milch oder ohne?")

    def test_unparseable_reply_sends_raw_correction_without_audio(self):
        bot = MagicMock()
        storage = FakeStorage(status=CONVERSATION_STATUS, history=[])
        handle_conversation_reply(bot, 123, "Hallo", storage, gemini_returning("Bravo!"))
        bot.send_message.assert_called_once()
        self.assertEqual(bot.send_message.call_args[0], (123, "Bravo!"))
        self.assertIsNotNone(bot.send_message.call_args.kwargs["reply_markup"])
        bot.send_audio.assert_not_called()
        self.assertEqual(storage.history, [{"role": "user", "text": "Hallo"}])

    @patch("handlers.conversation.create_audio_buffer", side_effect=RuntimeError("tts down"))
    def test_audio_failure_falls_back_to_hidden_text(self, _tts):
        bot = MagicMock()
        storage = FakeStorage(status=CONVERSATION_STATUS, history=[])
        handle_conversation_reply(bot, 123, "Hallo", storage, gemini_returning(REPLY_JSON))
        bot.send_audio.assert_not_called()
        sent = [c[0][1] for c in bot.send_message.call_args_list]
        self.assertTrue(any("<tg-spoiler>" in text for text in sent))


class TestRouting(unittest.TestCase):
    """register_handlers dispatch: conversation/stop precedence, replies in mode."""

    def _handler(self, storage):
        from handlers.telegram import register_handlers

        bot = MagicMock()
        captured = {}

        def message_handler(func=None):
            def decorator(fn):
                captured["fn"] = fn
                return fn
            return decorator

        bot.message_handler.side_effect = message_handler
        register_handlers(
            bot=bot,
            storage=storage,
            gemini=MagicMock(),
            trigger_morning_task_fn=MagicMock(),
        )
        return bot, captured["fn"]

    def _message(self, text):
        message = MagicMock()
        message.text = text
        message.chat.id = 123
        message.message_id = 1
        return message

    def _run_threads_inline(self):
        class InlineThread:
            def __init__(self, target=None, args=(), daemon=None):
                self._target, self._args = target, args

            def start(self):
                self._target(*self._args)

        return patch("handlers.telegram.threading.Thread", InlineThread)

    def test_conversation_command_starts_mode_case_insensitive(self):
        storage = FakeStorage()
        _bot, handler = self._handler(storage)
        with self._run_threads_inline(), patch(
            "handlers.telegram.start_conversation"
        ) as start:
            handler(self._message("  Conversation "))
        start.assert_called_once()

    def test_any_message_in_mode_is_a_reply_even_traduzione(self):
        storage = FakeStorage(status=CONVERSATION_STATUS)
        _bot, handler = self._handler(storage)
        with self._run_threads_inline(), patch(
            "handlers.telegram.handle_conversation_reply"
        ) as reply:
            handler(self._message("traduzione"))
            handler(self._message("Ich möchte einen Kaffee"))
        self.assertEqual(reply.call_count, 2)
        self.assertEqual(reply.call_args_list[0][0][2], "traduzione")

    def test_stop_in_mode_ends_it_and_commands_work_outside(self):
        storage = FakeStorage(status=CONVERSATION_STATUS, history=[{"role": "user", "text": "x"}])
        bot, handler = self._handler(storage)
        handler(self._message("stop"))
        self.assertEqual(storage.status, "")

        # Outside the mode, "?" is help again.
        handler(self._message("?"))
        help_text = bot.reply_to.call_args[0][1]
        self.assertIn("conversation", help_text)
        self.assertIn("stop", help_text)


if __name__ == "__main__":
    unittest.main()


class TestVoiceNoteSending(unittest.TestCase):
    """Conversation audio as voice note, not playlist audio.

    send_audio files join Telegram's music playlist and
    auto-play old sentences (Federico, 2026-12-22); voice
    notes (OGG/Opus) do not. Transcode failure falls back to
    send_audio so the conversation never breaks.
    """

    def _send(self, bot, return_value):
        from handlers.conversation import send_sentence_audio
        with patch(
            "handlers.conversation.create_audio_buffer",
            return_value=MagicMock(),
        ), patch(
            "handlers.conversation.transcode_mp3_to_ogg_opus",
            return_value=return_value,
        ):
            send_sentence_audio(bot, 123, "Guten Morgen!", "Buongiorno!")

    def test_voice_note_preferred(self):
        bot = MagicMock()
        self._send(bot, return_value=MagicMock())
        bot.send_voice.assert_called_once()
        bot.send_audio.assert_not_called()
        self.assertIn(
            "Guten Morgen", bot.send_voice.call_args.kwargs["caption"])

    def test_transcode_failure_falls_back_to_audio(self):
        bot = MagicMock()
        self._send(bot, return_value=None)
        bot.send_voice.assert_not_called()
        bot.send_audio.assert_called_once()

    def test_send_voice_failure_falls_back_to_audio(self):
        bot = MagicMock()
        bot.send_voice.side_effect = RuntimeError("telegram down")
        self._send(bot, return_value=MagicMock())
        bot.send_audio.assert_called_once()


class TestConversationDevelopment(unittest.TestCase):
    """Goal + hook + open thread keep the conversation moving.

    Federico, 2026-12-22: after a couple of messages the
    conversation was hard to develop. The scenario now has a
    concrete goal, every next sentence ends with a hook, and
    goal/open_thread ride hidden in history (scenario pinned
    against the 7-message cap).
    """

    def test_prompts_carry_goal_hook_and_open_thread(self):
        from prompts import Prompts
        start = Prompts.conversation_start("ctx", "al caffè", level="A2")
        self.assertIn('"conversation_goal"', start)
        self.assertIn('"open_thread"', start)
        self.assertIn("domanda aperta o con una scelta", start)
        reply = Prompts.conversation_reply(
            "ctx", "[]", "Ich möchte Kaffee.", level="A2")
        self.assertIn("Chiudi SEMPRE con un aggancio", reply)
        self.assertIn("scelta tra due opzioni", reply)
        self.assertIn("Riprendi qualcosa di concreto", reply)
        self.assertIn("elemento nuovo", reply)
        self.assertIn('"open_thread"', reply)
        self.assertIn("conversation_goal", reply)

    def test_scenario_pinned_against_history_cap(self):
        from services.storage import trim_conversation_history
        messages = [{"role": "scenario", "text": "s",
                     "conversation_goal": "ordinare"}] + [
            {"role": "user", "text": f"m{i}"} for i in range(10)]
        trimmed = trim_conversation_history(messages)
        self.assertEqual(len(trimmed), 7)
        self.assertEqual(trimmed[0]["conversation_goal"], "ordinare")
        self.assertEqual(trimmed[-1]["text"], "m9")

    def test_goal_and_open_thread_stored_hidden(self):
        storage = FakeStorage()
        bot = MagicMock()
        gemini = gemini_returning(json.dumps({
            "scenario_intro_it": "Sei al caffè.",
            "person_name": "Lena", "person_role_it": "la barista",
            "first_sentence_de": "Möchtest du Kaffee oder Tee?",
            "first_sentence_it": "Vuoi caffè o tè?",
            "conversation_goal": "ordinare, chiedere, pagare",
            "open_thread": "scelta della bevanda",
        }))
        with patch(
            "handlers.conversation.create_audio_buffer",
            return_value=MagicMock(),
        ), patch(
            "handlers.conversation.transcode_mp3_to_ogg_opus",
            return_value=MagicMock(),
        ):
            start_conversation(bot, 123, storage, gemini)
        history = storage.get_conversation_history(123)
        self.assertEqual(
            history[0]["conversation_goal"], "ordinare, chiedere, pagare")
        self.assertEqual(history[1]["open_thread"], "scelta della bevanda")
        # Hidden: never in the visible intro message.
        intro = bot.send_message.call_args[0][1]
        self.assertNotIn("ordinare, chiedere", intro)


class TestCorrectionFormat(unittest.TestCase):
    """Three-part correction, rendered in code (2026-12-23).

    Gemini emitted <br> in correction_it; Telegram HTML has
    no <br>, the HTML send failed, and the plain fallback
    showed raw tags. Now Gemini returns plain-text fields
    and the bot renders Correzione / Spiegazione / Risposta
    migliore deterministically. open_thread + warning stay.
    """

    def test_render_three_parts_escaped(self):
        from handlers.conversation import _render_correction
        out = _render_correction({
            "correction_de": "Ich fühle mich seit fünf Tagen schlecht.",
            "explanation_it": "- Serve il riflessivo <mich> & il dativo.",
            "best_reply_de": "Guten Tag, ich fühle mich seit fünf "
                             "Tagen schrecklich. Können Sie mir "
                             "helfen?",
            "best_reply_it": "Buongiorno, mi sento malissimo da "
                             "cinque giorni. Può aiutarmi?",
        })
        self.assertIn("<b>Correzione:</b>", out)
        self.assertIn("<b>Spiegazione:</b>", out)
        self.assertIn("<b>Risposta migliore:</b>", out)
        self.assertIn("&lt;mich&gt; &amp;", out)
        self.assertNotIn("<br", out)

    def test_legacy_br_normalised(self):
        from handlers.conversation import _render_correction
        out = _render_correction({
            "correction_it": "<b>Correzione:</b> x<br><br>Note:<br>- y"})
        self.assertNotIn("<br", out)
        self.assertIn("x\n\nNote:\n- y", out)

    def test_prompt_fields_and_preserved_contract(self):
        from prompts import Prompts
        reply = Prompts.conversation_reply(
            "ctx", "[]", "Ich fühle schlecht.", level="A2")
        for field in ('"correction_de"', '"explanation_it"',
                      '"best_reply_de"', '"best_reply_it"',
                      '"next_sentence_de"', '"open_thread"',
                      '"warning"'):
            self.assertIn(field, reply)
        self.assertIn("niente HTML", reply)
        self.assertIn("Chiudi SEMPRE con un aggancio", reply)


class TestEdgeTtsVoice(unittest.TestCase):
    """Neural voice primary, gTTS fallback (2026-12-23)."""

    def test_edge_success_skips_gtts(self):
        from unittest.mock import patch as mpatch
        import services.tts as tts
        with mpatch.object(
            tts, "_create_edge_buffer",
            return_value=__import__("io").BytesIO(b"mp3"),
        ) as edge, mpatch.object(tts, "gTTS") as gtts:
            buf = tts.create_audio_buffer("Hallo!", voice="m")
        self.assertEqual(buf.read(), b"mp3")
        edge.assert_called_once()
        gtts.assert_not_called()

    def test_edge_failure_falls_back_to_gtts(self):
        from unittest.mock import patch as mpatch, MagicMock
        import services.tts as tts
        fake = MagicMock()
        fake.write_to_fp.side_effect = (
            lambda fp: fp.write(b"gtts-mp3"))
        with mpatch.object(
            tts, "_create_edge_buffer",
            side_effect=RuntimeError("endpoint down"),
        ), mpatch.object(tts, "gTTS", return_value=fake):
            buf = tts.create_audio_buffer("Hallo!")
        self.assertEqual(buf.read(), b"gtts-mp3")

    def test_voice_mapping(self):
        import services.tts as tts
        self.assertEqual(
            tts._EDGE_VOICES["de"]["f"], "de-DE-KatjaNeural")
        self.assertEqual(
            tts._EDGE_VOICES["de"]["m"], "de-DE-ConradNeural")

    def test_start_prompt_asks_person_voice(self):
        from prompts import Prompts
        start = Prompts.conversation_start("ctx", "al caffè", level="A2")
        self.assertIn('"person_voice"', start)


class TestBestReplyAndScenarioVariety(unittest.TestCase):
    """Best reply = student's best answer; varied scenarios.

    Federico, 2026-12-23: the LLM returned the best reply TO
    his message instead of the best reply he could have
    given; and service-only scenarios got boring.
    """

    def test_best_reply_is_students_own_answer(self):
        from prompts import Prompts
        reply = Prompts.conversation_reply(
            "ctx", "[]", "Ich fühle schlecht.", level="A2")
        self.assertIn(
            "migliore risposta che LO STUDENTE avrebbe potuto dare",
            reply)
        self.assertIn("NON è una risposta alla frase dello studente",
                      reply)
        self.assertIn('"best_reply_de"', reply)
        self.assertIn('"open_thread"', reply)
        self.assertIn('"warning"', reply)

    def test_scenario_hints_include_discussions(self):
        from handlers.conversation import SCENARIO_HINTS
        self.assertGreaterEqual(len(SCENARIO_HINTS), 30)
        joined = " ".join(SCENARIO_HINTS).lower()
        for topic in ("film", "hobby", "viaggi", "musica",
                      "sport", "infanzia", "tecnologia"):
            self.assertIn(topic, joined)

    def test_start_prompt_covers_discussion_goal(self):
        from prompts import Prompts
        start = Prompts.conversation_start(
            "ctx", "Due amici parlano di film.", level="A2")
        self.assertIn("discussione aperta", start)
        self.assertIn('"conversation_goal"', start)
        self.assertIn('"person_voice"', start)


class TestSlowReplay(unittest.TestCase):
    """Più lento button replays last sentence slower."""

    def test_slow_button_label_maps(self):
        from services.telegram_ux import canonical_input
        self.assertEqual(
            canonical_input("🐢 Più lento", in_conversation=True),
            "slow")

    def test_slow_replays_last_sentence_same_voice(self):
        from unittest.mock import MagicMock, patch
        import handlers.conversation as conv
        bot, storage = MagicMock(), MagicMock()
        storage.get_conversation_history.return_value = [
            {"role": "scenario", "text": "x", "person_voice": "m"},
            {"role": "assistant", "text": "Guten Morgen!",
             "text_it": "Buongiorno!"},
        ]
        with patch.object(conv, "send_sentence_audio") as send:
            conv.handle_conversation_slow(bot, 123, storage)
        send.assert_called_once_with(
            bot, 123, "Guten Morgen!", "Buongiorno!",
            voice="m", slow=True)

    def test_tts_slow_rate(self):
        import inspect
        from services import tts
        self.assertIn('"-35%" if slow', inspect.getsource(tts))
        self.assertIn("slow=slow", inspect.getsource(tts))
