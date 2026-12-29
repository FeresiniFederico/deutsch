"""Lesson media buttons + Telegram file_id cache (0026).

Audio lesson + skit clip per chapter: first send downloads
from object storage and stores Telegram's file_id, repeats
resend by file_id, an invalidated file_id is re-downloaded
and replaced exactly once, missing media degrades politely.
"""
import os
import sys
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

from tests.stubs import install_stubs

install_stubs()

from handlers import lessons as lh  # noqa: E402
from services import lesson_media as lm  # noqa: E402
from tests.test_lessons import FakeLessonStorage, _call  # noqa: E402

CHAPTER = {
    "chapter_id": 5, "level_code": "A1",
    "slug": "pronomi-personali-presente-regolare",
    "position": 10, "title_it": "Presentarsi",
    "content": "Contenuto", "content_version": 1,
    "exercise_count": 10,
}
BASE = "https://objectstorage.example/n/ns/b/media/o"


class FakeMediaStorage(FakeLessonStorage):
    """Lesson storage + in-memory lesson_media rows."""

    def __init__(self, chapters=None):
        super().__init__(
            chapters=chapters if chapters is not None
            else [dict(CHAPTER)], level="A1")
        self.media = {}

    def get_lesson_media(self, level_code, slug, kind):
        row = self.media.get((level_code, slug, kind))
        return dict(row) if row else None

    def set_lesson_media_file_id(self, level_code, slug, kind,
                                 object_key, file_id):
        self.media[(level_code, slug, kind)] = {
            "object_key": object_key,
            "telegram_file_id": file_id,
        }


def _bot(audio_id="AUDIO1", video_id="VIDEO1"):
    bot = MagicMock()
    bot.send_audio.return_value = SimpleNamespace(
        audio=SimpleNamespace(file_id=audio_id))
    bot.send_video.return_value = SimpleNamespace(
        video=SimpleNamespace(file_id=video_id))
    return bot


def _downloader(calls):
    def download(base_url, key):
        calls.append((base_url, key))
        return b"media-bytes"
    return download


class TestButtons(unittest.TestCase):
    def test_lesson_message_has_media_buttons(self):
        bot, storage = _bot(), FakeMediaStorage()

        class FakeButton:
            def __init__(self, text, callback_data=None):
                self.text = text
                self.callback_data = callback_data

        class FakeMarkup:
            def __init__(self):
                self.keyboard = []

            def row(self, *buttons):
                self.keyboard.append(list(buttons))

        with patch.object(lh, "InlineKeyboardButton", FakeButton), \
                patch.object(lh, "InlineKeyboardMarkup", FakeMarkup):
            self.assertTrue(lh.open_chapter(bot, storage, 123, 5))
        markup = bot.send_rich_message.call_args.kwargs["reply_markup"]
        rows = markup.keyboard
        labels = [[b.text for b in row] for row in rows]
        data = [[b.callback_data for b in row] for row in rows]
        self.assertEqual(labels[0], [
            "🎧 Ascolta la lezione", "🎬 Guarda la scenetta"])
        self.assertEqual(data[0], [
            "lesson:media:audio:5", "lesson:media:video:5"])
        # Existing flow untouched below the media row.
        self.assertIn("✏️ Esercizi", labels[1])
        self.assertIn("← Capitoli", labels[2])

    def test_media_callback_routes_to_sender(self):
        bot, storage = _bot(), FakeMediaStorage()
        with patch.object(lh, "send_lesson_media",
                          return_value=True) as sender, \
                patch.object(lh, "settings", SimpleNamespace(
                    lesson_media_base_url=BASE)):
            handled = lh.handle_lesson_callback(
                bot, _call("lesson:media:video:5"), storage)
        self.assertTrue(handled)
        sender.assert_called_once()
        args = sender.call_args.args
        self.assertEqual(args[3]["slug"], CHAPTER["slug"])
        self.assertEqual(args[4], "video")
        self.assertEqual(args[5], BASE)


class TestSendLessonMedia(unittest.TestCase):
    def test_first_send_downloads_and_stores_file_id(self):
        bot, storage, calls = _bot(), FakeMediaStorage(), []
        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "audio", BASE,
            downloader=_downloader(calls))
        self.assertTrue(ok)
        self.assertEqual(calls, [(
            BASE,
            "A1/pronomi-personali-presente-regolare/audio.mp3")])
        sent_media = bot.send_audio.call_args.args[1]
        self.assertEqual(
            sent_media.name,
            "A1-pronomi-personali-presente-regolare.mp3")
        kwargs = bot.send_audio.call_args.kwargs
        self.assertEqual(kwargs["title"], "Presentarsi")
        self.assertEqual(
            kwargs["performer"], "Deutsch in der Tasche")
        row = storage.get_lesson_media(
            "A1", CHAPTER["slug"], "audio")
        self.assertEqual(row["telegram_file_id"], "AUDIO1")

    def test_cached_file_id_reused_no_download(self):
        bot, storage = _bot(), FakeMediaStorage()
        storage.set_lesson_media_file_id(
            "A1", CHAPTER["slug"], "video",
            lm.object_key("A1", CHAPTER["slug"], "video"),
            "CACHED9")
        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "video", BASE,
            downloader=MagicMock(
                side_effect=AssertionError("must not download")))
        self.assertTrue(ok)
        self.assertEqual(
            bot.send_video.call_args.args[1], "CACHED9")

    def test_invalid_file_id_redownloads_and_replaces(self):
        bot, storage, calls = _bot(video_id="FRESH2"), \
            FakeMediaStorage(), []
        storage.set_lesson_media_file_id(
            "A1", CHAPTER["slug"], "video",
            lm.object_key("A1", CHAPTER["slug"], "video"),
            "STALE")
        bot.send_video.side_effect = [
            Exception(
                "Bad Request: wrong remote file identifier "
                "specified: Wrong string length"),
            SimpleNamespace(
                video=SimpleNamespace(file_id="FRESH2")),
        ]
        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "video", BASE,
            downloader=_downloader(calls))
        self.assertTrue(ok)
        self.assertEqual(bot.send_video.call_count, 2)
        self.assertEqual(len(calls), 1)
        row = storage.get_lesson_media(
            "A1", CHAPTER["slug"], "video")
        self.assertEqual(row["telegram_file_id"], "FRESH2")

    def test_other_resend_error_no_retry_visible_message(self):
        bot, storage = _bot(), FakeMediaStorage()
        storage.set_lesson_media_file_id(
            "A1", CHAPTER["slug"], "audio",
            lm.object_key("A1", CHAPTER["slug"], "audio"),
            "CACHED9")
        bot.send_audio.side_effect = Exception(
            "Forbidden: bot was blocked by the user")
        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "audio", BASE,
            downloader=MagicMock(
                side_effect=AssertionError("must not download")))
        self.assertFalse(ok)
        bot.send_audio.assert_called_once()
        bot.send_message.assert_called_once_with(
            123, lm.ERROR_TEXT)
        # Cache untouched: error was not about the file_id.
        row = storage.get_lesson_media(
            "A1", CHAPTER["slug"], "audio")
        self.assertEqual(row["telegram_file_id"], "CACHED9")

    def test_missing_object_polite_unavailable(self):
        bot, storage = _bot(), FakeMediaStorage()

        def missing(base_url, key):
            raise urllib.error.HTTPError(
                base_url, 404, "Not Found", None, None)

        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "video", BASE,
            downloader=missing)
        self.assertFalse(ok)
        bot.send_video.assert_not_called()
        bot.send_message.assert_called_once_with(
            123, lm.UNAVAILABLE_TEXT["video"])

    def test_unconfigured_base_url_polite_unavailable(self):
        bot, storage = _bot(), FakeMediaStorage()
        ok = lm.send_lesson_media(
            bot, storage, 123, CHAPTER, "audio", "",
            downloader=MagicMock(
                side_effect=AssertionError("must not download")))
        self.assertFalse(ok)
        bot.send_message.assert_called_once_with(
            123, lm.UNAVAILABLE_TEXT["audio"])

    def test_invalid_error_detection(self):
        self.assertTrue(lm.is_invalid_file_id_error(Exception(
            "Bad Request: wrong file identifier/HTTP URL "
            "specified")))
        self.assertFalse(lm.is_invalid_file_id_error(Exception(
            "Too Many Requests: retry after 5")))


class TestOracleShapes(unittest.TestCase):
    """SQL shapes + Oracle ''=NULL read-back, fake pool."""

    def _storage(self, rows):
        from services.oracle_storage import OracleStorage
        storage = OracleStorage.__new__(OracleStorage)
        storage._queries = []
        storage._writes = []

        def query_one(sql, params):
            storage._queries.append((sql, params))
            return rows.pop(0) if rows else None

        def write(sql, params):
            storage._writes.append((sql, params))
            return 1

        storage._query_one = query_one
        storage._write = write
        return storage

    def test_get_and_upsert_binds(self):
        storage = self._storage([("A1/x/audio.mp3", None)])
        row = storage.get_lesson_media("a1", "x", "audio")
        self.assertEqual(row, {
            "object_key": "A1/x/audio.mp3",
            "telegram_file_id": None,
        })
        storage.set_lesson_media_file_id(
            "a1", "x", "audio", "A1/x/audio.mp3", "FID")
        sql, binds = storage._writes[0]
        self.assertIn("MERGE INTO lesson_media", sql)
        self.assertEqual(binds["level_code"], "A1")
        self.assertEqual(binds["file_id"], "FID")

    def test_missing_table_degrades_to_miss(self):
        storage = self._storage([])
        storage._query_one = MagicMock(
            side_effect=Exception("ORA-00942: table missing"))
        self.assertIsNone(
            storage.get_lesson_media("A1", "x", "audio"))


if __name__ == "__main__":
    unittest.main()
