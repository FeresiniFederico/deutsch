"""
Text-to-speech: Microsoft Edge neural voices, gTTS fallback.

gTTS (Google Translate's unofficial endpoint) sounds robotic
(Federico, 2026-12-23). edge-tts uses Edge's neural voices
(de-DE-KatjaNeural / de-DE-ConradNeural): free, no account
or API key, synthesis on Microsoft's servers so the micro
instances do no extra work. It is an unofficial endpoint,
same risk class as gTTS, so any failure falls back to gTTS
and audio never breaks.
"""
import asyncio
import io
import logging
import shutil
import subprocess
from gtts import gTTS

logger = logging.getLogger(__name__)


# Edge neural voices per language/voice hint. "f"/"m" come
# from the conversation scenario person; default female.
_EDGE_VOICES = {
    "de": {
        "f": "de-DE-KatjaNeural",
        "m": "de-DE-ConradNeural",
    },
}


async def _edge_tts_bytes(text: str, voice: str,
                          rate_percent: int = -10) -> bytes:
    import edge_tts
    communicate = edge_tts.Communicate(
        text, voice, rate=f"{rate_percent:+d}%")
    chunks = []
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    return b"".join(chunks)


def _create_edge_buffer(text, lang, voice, filename, rate_percent=-10):
    voices = _EDGE_VOICES.get(lang)
    if not voices:
        return None
    edge_voice = voices.get(voice) or voices["f"]
    data = asyncio.run(asyncio.wait_for(
        _edge_tts_bytes(text, edge_voice, rate_percent=rate_percent), timeout=20))
    if not data:
        raise RuntimeError("edge-tts returned no audio")
    buffer = io.BytesIO(data)
    buffer.name = filename
    return buffer


def create_audio_buffer(text: str, lang: str = "de", filename: str = "audio.mp3", voice: str | None = None, rate_percent: int = -10) -> io.BytesIO:
    """Converts text into an in-memory MP3 BytesIO buffer.

    Edge neural voice first (German), gTTS fallback on any
    failure; ``voice`` is an "f"/"m" hint, ignored otherwise.
    ``rate_percent`` is the speech-rate adjustment (0 =
    native pace); gTTS fallback only knows slow on/off, so
    any rate at or below -20% maps to its slow mode.
    """
    if not text.strip():
        raise ValueError("Cannot generate audio from empty text.")

    logger.info("Generating audio for text (length %d) with lang='%s'", len(text), lang)
    try:
        buffer = _create_edge_buffer(text, lang, voice, filename, rate_percent=rate_percent)
        if buffer is not None:
            return buffer
    except Exception as e:
        logger.warning(
            "edge-tts failed (%s); falling back to gTTS", e)
    tts = gTTS(text=text, lang=lang, slow=rate_percent <= -20)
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
