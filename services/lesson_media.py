"""Lesson media: long explanation audio + final skit clip.

Files live in an OCI Object Storage bucket (Always Free tier)
under a stable key convention::

    <level>/<slug>/audio.mp3       long lesson audio
    <level>/<slug>/scenetta.mp4    final skit clip

The bot downloads a file only when it must upload it to
Telegram. After the first successful send, Telegram's
``file_id`` is stored in Oracle (``lesson_media`` table,
migration 0026) and every later request resends by file_id:
no download, no re-upload, on either instance.

If Telegram rejects the cached file_id as invalid, the file is
downloaded again, sent fresh, and the stored file_id is
replaced (one recovery attempt, never a loop). Other send
errors are reported to the user without retrying, so a
transient failure cannot duplicate or spin.

Unconfigured base URL or a missing object degrades to a polite
"not available yet" message; the lesson flow is unaffected.
"""
import io
import logging
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

KINDS = ("audio", "video")

_FILENAMES = {"audio": "audio.mp3", "video": "scenetta.mp4"}

UNAVAILABLE_TEXT = {
    "audio": (
        "🎧 L'audio di questa lezione non è ancora disponibile. "
        "Riprova più tardi!"
    ),
    "video": (
        "🎬 La scenetta di questa lezione non è ancora "
        "disponibile. Riprova più tardi!"
    ),
}
ERROR_TEXT = (
    "⚠️ Non sono riuscito a inviare il contenuto. "
    "Riprova tra poco!"
)

# Telegram phrasings for a file_id it no longer accepts.
_INVALID_FILE_ID_MARKERS = (
    "wrong file identifier",
    "wrong remote file identifier",
    "invalid file_id",
    "file_id is invalid",
    "file_id invalid",
)


def object_key(level_code: str, slug: str, kind: str) -> str:
    """Bucket key for one lesson medium (see module docstring)."""
    return f"{level_code.upper()}/{slug}/{_FILENAMES[kind]}"


def is_invalid_file_id_error(exc: Exception) -> bool:
    """True only when Telegram rejected the file_id itself."""
    text = str(exc).lower()
    return any(marker in text for marker in _INVALID_FILE_ID_MARKERS)


def download_media(base_url: str, key: str,
                   timeout: int = 60) -> bytes:
    """GET ``base_url/key``; raises urllib errors to the caller."""
    url = base_url.rstrip("/") + "/" + urllib.parse.quote(key)
    request = urllib.request.Request(
        url, headers={"User-Agent": "deutsch-bot"})
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        return resp.read()


def _caption(chapter: dict, kind: str) -> str:
    title = chapter.get("title_it") or chapter.get("slug") or ""
    if kind == "audio":
        return f"🎧 Lezione {chapter['level_code']}: {title}"
    return f"🎬 Scenetta {chapter['level_code']}: {title}"


def _send(bot, chat_id, kind, media, caption, chapter):
    if kind == "audio":
        # Telegram shows title/performer in the music player;
        # the uploaded file name comes from the buffer name.
        return bot.send_audio(
            chat_id, media, caption=caption,
            title=chapter.get("title_it") or chapter.get("slug"),
            performer="Deutsch in der Tasche")
    return bot.send_video(chat_id, media, caption=caption)


def _sent_file_id(sent, kind: str) -> str | None:
    media = getattr(sent, kind, None)
    file_id = getattr(media, "file_id", None)
    return str(file_id) if file_id else None


def send_lesson_media(bot, storage, chat_id, chapter, kind,
                      base_url, downloader=download_media) -> bool:
    """Send one lesson medium, reusing/repairing the file_id.

    Returns True when the user received the media. Every
    failure path sends a visible Italian message; nothing is
    silent and nothing retries more than once.
    """
    level = chapter["level_code"]
    slug = chapter["slug"]
    caption = _caption(chapter, kind)

    row = None
    try:
        row = storage.get_lesson_media(level, slug, kind)
    except Exception as e:
        logger.warning(
            "Lesson media lookup failed %s/%s/%s: %s",
            level, slug, kind, e)

    cached_id = (row or {}).get("telegram_file_id")
    if cached_id:
        try:
            _send(bot, chat_id, kind, cached_id, caption, chapter)
            logger.info(
                "Resent lesson media by file_id %s/%s/%s.",
                level, slug, kind)
            return True
        except Exception as e:
            if not is_invalid_file_id_error(e):
                logger.error(
                    "Lesson media resend failed %s/%s/%s: %s",
                    level, slug, kind, e)
                bot.send_message(chat_id, ERROR_TEXT)
                return False
            logger.warning(
                "Cached file_id invalid for %s/%s/%s (%s); "
                "downloading fresh copy.", level, slug, kind, e)

    key = (row or {}).get("object_key") or object_key(level, slug, kind)
    if not base_url:
        logger.warning(
            "LESSON_MEDIA_BASE_URL unset; %s/%s/%s unavailable.",
            level, slug, kind)
        bot.send_message(chat_id, UNAVAILABLE_TEXT[kind])
        return False
    try:
        data = downloader(base_url, key)
    except Exception as e:
        logger.warning(
            "Lesson media download failed %s (%s): %s", key, kind, e)
        bot.send_message(chat_id, UNAVAILABLE_TEXT[kind])
        return False

    buf = io.BytesIO(data)
    buf.name = f"{level}-{slug}.{'mp3' if kind == 'audio' else 'mp4'}"
    try:
        sent = _send(bot, chat_id, kind, buf, caption, chapter)
    except Exception as e:
        logger.error(
            "Lesson media fresh send failed %s/%s/%s: %s",
            level, slug, kind, e)
        bot.send_message(chat_id, ERROR_TEXT)
        return False
    finally:
        buf.close()

    file_id = _sent_file_id(sent, kind)
    if file_id:
        try:
            storage.set_lesson_media_file_id(
                level, slug, kind, key, file_id)
            logger.info(
                "Stored lesson media file_id %s/%s/%s.",
                level, slug, kind)
        except Exception as e:
            # User already has the media; next request simply
            # downloads again. Visible in logs, never silent.
            logger.warning(
                "Could not store lesson media file_id "
                "%s/%s/%s: %s", level, slug, kind, e)
    else:
        logger.warning(
            "No file_id in Telegram response for %s/%s/%s; "
            "next request downloads again.", level, slug, kind)
    return True
