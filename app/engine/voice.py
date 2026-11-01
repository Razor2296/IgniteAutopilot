"""Speech-to-text for voice notes recorded in the composer (Gemini, inline audio)."""

import base64
import binascii

import httpx

from engine.logging_setup import get_logger
from engine.settings import get_secret, get_settings

logger = get_logger("voice")

GEMINI_GENERATE_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
"""Gemini generateContent endpoint (key in the x-goog-api-key header, never in the URL)."""

MAX_AUDIO_BYTES = 15 * 1024 * 1024
"""Largest voice note accepted inline by Gemini."""

STT_TIMEOUT_SECONDS = 90
"""HTTP timeout of one transcription."""

ALLOWED_AUDIO_MIME = ("audio/webm", "audio/ogg", "audio/wav", "audio/mpeg", "audio/mp4", "audio/aac", "audio/flac")
"""Audio types accepted from the composer."""

TRANSCRIBE_PROMPT = (
    "Transcribe this voice note exactly as spoken. The speaker most likely uses {language}. "
    "Return only the transcript text, without quotes, labels or commentary. "
    "If there is no intelligible speech, return an empty string."
)
"""Instruction sent with the audio."""


class TranscriptionError(RuntimeError):
    """User-safe transcription failure."""


def decode_audio(audio_base64: str, mime_type: str) -> bytes:
    """Validate and decode a base64 voice note (raises TranscriptionError)."""
    base_mime = (mime_type or "").split(";")[0].strip().lower()
    if base_mime not in ALLOWED_AUDIO_MIME:
        raise TranscriptionError(f"Formato de audio no soportado: {base_mime or 'desconocido'}")
    try:
        audio = base64.b64decode(audio_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TranscriptionError("El audio llegó dañado.") from exc
    if not audio:
        raise TranscriptionError("La nota de voz está vacía.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise TranscriptionError("La nota de voz es demasiado larga.")
    return audio


async def transcribe(audio_base64: str, mime_type: str) -> str:
    """Return the transcript of a voice note; raises TranscriptionError with a user-safe message."""
    audio = decode_audio(audio_base64, mime_type)
    key = get_secret("GEMINI_API_KEY")
    if not key:
        raise TranscriptionError("La transcripción no está configurada (falta GEMINI-API-KEY).")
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
        raise TranscriptionError("No pude transcribir la nota de voz. Inténtalo de nuevo.") from exc
    parts = (payload.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts).strip().strip('"')
    logger.info("Voice note transcribed (%d bytes audio -> %d chars)", len(audio), len(text))
    return text
