"""
Text-to-speech conversion service using gTTS.
"""
import io
import logging
import shutil
import subprocess
from gtts import gTTS

logger = logging.getLogger(__name__)


def create_audio_buffer(text: str, lang: str = "de", filename: str = "audio.mp3") -> io.BytesIO:
    """Converts text into an in-memory MP3 BytesIO buffer."""
    if not text.strip():
        raise ValueError("Cannot generate audio from empty text.")

    logger.info("Generating audio for text (length %d) with lang='%s'", len(text), lang)
    tts = gTTS(text=text, lang=lang, slow=False)
    buffer = io.BytesIO()
    tts.write_to_fp(buffer)
    buffer.seek(0)
    buffer.name = filename
    return buffer


def transcode_mp3_to_ogg_opus(mp3_buffer) -> io.BytesIO | None:
    """Transcode an MP3 buffer to OGG/Opus for Telegram voice notes.

    Conversation sentences sent via send_audio land in
    Telegram's music-player playlist, so playback auto-advances
    into old sentences (Federico, 2026-12-22). Voice notes
    (send_voice, OGG/Opus only) do not join that playlist.
    Transcoding a few seconds of speech is ~0.1-0.4s CPU and
    roughly halves the upload size. Returns None when ffmpeg
    is unavailable or transcoding fails, so callers fall back
    to send_audio and the conversation never breaks.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        # Instances have no system ffmpeg (verified
        # 2026-12-22); imageio-ffmpeg ships a static binary
        # installed by the deploy's pip install step.
        try:
            import imageio_ffmpeg
            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg = None
    if not ffmpeg:
        logger.warning("ffmpeg not found; voice-note transcoding unavailable")
        return None
    try:
        mp3_buffer.seek(0)
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-i", "pipe:0",
             "-codec:a", "libopus", "-b:a", "24k",
             "-application", "voip", "-f", "ogg", "pipe:1"],
            input=mp3_buffer.read(),
            capture_output=True, timeout=15,
        )
    except Exception as e:
        logger.warning("Opus transcoding failed: %s", e)
        return None
    finally:
        try:
            mp3_buffer.seek(0)
        except Exception:
            pass
    if result.returncode != 0 or not result.stdout:
        logger.warning(
            "Opus transcoding failed (rc=%s): %s",
            result.returncode, result.stderr[:200],
        )
        return None
    buffer = io.BytesIO(result.stdout)
    buffer.name = "conversazione.ogg"
    return buffer
