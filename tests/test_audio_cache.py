"""Audio file_id cache: generate on first request only, resend
by Telegram file_id afterwards, invalidate on new exercise,
regenerate on stale file_id."""
import io
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tests.stubs import install_stubs

install_stubs()

from handlers import telegram as tg  # noqa: E402
from services.storage import StorageService  # noqa: E402


class FakeStorage(StorageService):
    """Minimal storage with the in-process audio cache default."""

    def __init__(self, exercise="Traduci: ieri sono andato a casa."):
        self.exercise = exercise

    def get_context(self, chat_id=None):
        return "der Alltag = la vita quotidiana"

    def read_full_context(self, chat_id=None):
        return self.get_context(chat_id)

    def update_context(self, text, chat_id=None):
        pass

    def replace_context(self, text, chat_id=None):
        pass

    def get_exercise(self, chat_id=None):
        return self.exercise

    def update_exercise(self, text, chat_id=None):
        self.exercise = text
        self.clear_audio_cache(chat_id)

    def get_streak(self, chat_id=None):
        return (0, 0)

    def update_streak(self, streak, max_streak, chat_id=None):
        pass

    def get_last_run_date(self, chat_id=None):
        return None

    def update_last_run_date(self, date_str, chat_id=None):
        pass

    def get_conversation_status(self, chat_id):
        return ""

    def set_conversation_status(self, chat_id, status):
        pass

    def get_conversation_history(self, chat_id):
        return []

    def set_conversation_history(self, chat_id, messages):
        pass


def _bot(file_id="FILE123"):
    bot = MagicMock()
    bot.send_audio.return_value = SimpleNamespace(
        audio=SimpleNamespace(file_id=file_id),
    )
    return bot


def _gemini(text="Gestern bin ich nach Hause gegangen."):
    gemini = MagicMock()
    gemini.generate_content.return_value = text
    return gemini


class AudioCacheTest(unittest.TestCase):
    def _run(self, bot, storage, gemini, buffers=None):
        def fake_buffer(text, lang="de", filename="audio.mp3"):
            buf = io.BytesIO(b"mp3-bytes")
            buf.name = filename
            if buffers is not None:
                buffers.append(buf)
            return buf

        with patch.object(tg, "create_audio_buffer", fake_buffer):
            tg.handle_audio_command(bot, 42, storage, gemini)

    def test_first_request_generates_and_stores_file_id(self):
        bot, storage, gemini = _bot(), FakeStorage(), _gemini()
        buffers = []
        self._run(bot, storage, gemini, buffers)
        gemini.generate_content.assert_called_once()
        bot.send_audio.assert_called_once()
        # Uploaded buffer closed after send: nothing kept on disk.
        self.assertTrue(buffers[0].closed)
        cached = storage.get_audio_cache(42)
        self.assertEqual(cached["file_id"], "FILE123")
        self.assertEqual(
            cached["exercise_hash"],
            tg.exercise_audio_hash(storage.exercise),
        )
        self.assertIn("Gestern", cached["caption"])

    def test_repeat_request_resends_by_file_id_no_gemini_no_tts(self):
        bot, storage, gemini = _bot(), FakeStorage(), _gemini()
        self._run(bot, storage, gemini)
        bot.reset_mock()
        gemini.reset_mock()
        with patch.object(
            tg, "create_audio_buffer",
            side_effect=AssertionError("TTS must not run on cache hit"),
        ):
            tg.handle_audio_command(bot, 42, storage, gemini)
        gemini.generate_content.assert_not_called()
        bot.send_audio.assert_called_once()
        args, kwargs = bot.send_audio.call_args
        self.assertEqual(args[1], "FILE123")
        self.assertIn("Gestern", kwargs["caption"])

    def test_new_exercise_invalidates_cache(self):
        bot, storage, gemini = _bot(), FakeStorage(), _gemini()
        self._run(bot, storage, gemini)
        storage.update_exercise("Traduci: domani vado al lavoro.", 42)
        self.assertIsNone(storage.get_audio_cache(42))
        bot.reset_mock()
        gemini.reset_mock()
        self._run(bot, storage, gemini)
        gemini.generate_content.assert_called_once()

    def test_hash_mismatch_regenerates_even_if_not_cleared(self):
        bot, storage, gemini = _bot(), FakeStorage(), _gemini()
        storage.set_audio_cache(42, "OLDFILE", "0" * 64, "old")
        self._run(bot, storage, gemini)
        gemini.generate_content.assert_called_once()
        self.assertEqual(
            storage.get_audio_cache(42)["file_id"], "FILE123",
        )

    def test_stale_file_id_resend_failure_regenerates(self):
        bot, storage, gemini = _bot("NEWFILE"), FakeStorage(), _gemini()
        ex_hash = tg.exercise_audio_hash(storage.exercise)
        storage.set_audio_cache(42, "STALE", ex_hash, "cap")
        bot.send_audio.side_effect = [
            Exception("wrong file_id"),
            SimpleNamespace(audio=SimpleNamespace(file_id="NEWFILE")),
        ]
        self._run(bot, storage, gemini)
        gemini.generate_content.assert_called_once()
        self.assertEqual(bot.send_audio.call_count, 2)
        self.assertEqual(
            storage.get_audio_cache(42)["file_id"], "NEWFILE",
        )

    def test_no_exercise_no_generation(self):
        bot, storage, gemini = _bot(), FakeStorage(""), _gemini()
        self._run(bot, storage, gemini)
        gemini.generate_content.assert_not_called()
        bot.send_audio.assert_not_called()


if __name__ == "__main__":
    unittest.main()
