"""Speech-to-text for voice notes recorded in the composer (Gemini, inline audio)."""

import base64
import binascii
import re
import uuid
from pathlib import Path

import httpx

from backend.core.i18n import tr
from backend.core.logging_setup import get_logger
from backend.core.paths import data_dir
from backend.core.settings import GEMINI_KEY_ENV, get_secret, get_settings
from backend.core.tuning import tuning

logger = get_logger("voice")

GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
"""Gemini generateContent endpoint (key in the x-goog-api-key header, never in the URL)."""

MAX_AUDIO_BYTES = tuning("voice_processor", "max_audio_bytes")
"""Largest voice note accepted inline by Gemini."""

STT_TIMEOUT_SECONDS = tuning("voice_processor", "stt_timeout_seconds")
"""HTTP timeout of one transcription."""

ALLOWED_AUDIO_MIME = ("audio/webm", "audio/ogg", "audio/wav", "audio/mpeg", "audio/mp4", "audio/aac", "audio/flac")
"""Audio types accepted from the composer."""

TRANSCRIBE_PROMPT = (
    "Transcribe this voice note exactly as spoken. The speaker most likely uses {language}. "
    "Return only the transcript text, without quotes, labels or commentary. "
    "If there is no intelligible speech, return an empty string."
)
"""Instruction sent with the audio."""


VOICE_ID = re.compile(r"^vn_[0-9a-f]{20}$")
"""Shape of a stored voice-note id (it becomes a file name)."""

MIME_EXTENSIONS = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/aac": ".aac", "audio/flac": ".flac"}
"""File extension used for each accepted audio type."""


class TranscriptionError(RuntimeError):
    """User-safe transcription failure."""


def voice_dir() -> Path:
    """Return the folder that keeps voice notes so the chat history can replay them."""
    folder = data_dir() / "voice"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def save_voice_note(audio: bytes, mime_type: str) -> str:
    """Store a voice note and return its id."""
    base_mime = mime_type.split(";")[0].strip().lower()
    voice_id = f"vn_{uuid.uuid4().hex[:20]}"
    try:
        (voice_dir() / f"{voice_id}{MIME_EXTENSIONS.get(base_mime, '.webm')}").write_bytes(audio)
    except OSError as exc:
        logger.error("Voice note not saved: %s", exc)
        return ""
    return voice_id


def load_voice_note(voice_id: str) -> tuple[str, str] | None:
    """Return (base64 audio, mime type) of a stored voice note, or None."""
    if not VOICE_ID.match(voice_id or ""):
        return None
    for mime, extension in MIME_EXTENSIONS.items():
        path = voice_dir() / f"{voice_id}{extension}"
        if path.is_file():
            try:
                return base64.b64encode(path.read_bytes()).decode("ascii"), mime
            except OSError as exc:
                logger.error("Voice note %s unreadable: %s", voice_id, exc)
                return None
    return None


def decode_audio(audio_base64: str, mime_type: str) -> bytes:
    """Validate and decode a base64 voice note (raises TranscriptionError)."""
    base_mime = (mime_type or "").split(";")[0].strip().lower()
    if base_mime not in ALLOWED_AUDIO_MIME:
        raise TranscriptionError(tr("voice_bad_format", mime=base_mime or tr("voice_unknown")))
    try:
        audio = base64.b64decode(audio_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TranscriptionError(tr("voice_damaged")) from exc
    if not audio:
        raise TranscriptionError(tr("voice_empty"))
    if len(audio) > MAX_AUDIO_BYTES:
        raise TranscriptionError(tr("voice_too_long"))
    return audio


async def transcribe(audio_base64: str, mime_type: str) -> str:
    """Return the transcript of a voice note; raises TranscriptionError with a user-safe message."""
    audio = decode_audio(audio_base64, mime_type)
    key = get_secret(GEMINI_KEY_ENV)
    if not key:
        raise TranscriptionError(tr("voice_not_configured"))
    settings = get_settings()
    body = {
        "contents": [{"role": "user", "parts": [
            {"inline_data": {"mime_type": mime_type.split(";")[0], "data": base64.b64encode(audio).decode("ascii")}},
            {"text": TRANSCRIBE_PROMPT.format(language=settings.profile.language)},
        ]}],
        "generationConfig": {"temperature": 0},
    }
    url = GEMINI_GENERATE_URL.format(model=settings.stt_model)
    try:
        async with httpx.AsyncClient(timeout=STT_TIMEOUT_SECONDS) as client:
            response = await client.post(url, json=body, headers={"x-goog-api-key": key})
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.error("Gemini transcription failed: %s", exc)
        raise TranscriptionError(tr("voice_failed")) from exc
    parts = (payload.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts).strip().strip('"')
    logger.info("Voice note transcribed (%d bytes audio -> %d chars)", len(audio), len(text))
    return text
