"""Voice notes: audio validation, user-safe errors and the transcribe endpoint (Gemini mocked)."""

import base64
import logging
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from backend.voice import voice_processor as voice
from backend.voice.voice_processor import TranscriptionError, decode_audio
from server import main as server

logger = logging.getLogger(__name__)

TOKEN = "t" * 43
"""Engine token used by the endpoint tests."""


def test_decode_accepts_webm_with_codec_suffix():
    """MediaRecorder's `audio/webm;codecs=opus` is accepted."""
    assert decode_audio(base64.b64encode(b"abc").decode(), "audio/webm;codecs=opus") == b"abc"


@pytest.mark.parametrize(("payload", "mime"), [
    (base64.b64encode(b"abc").decode(), "video/mp4"),
    ("not-base64!!", "audio/webm"),
    ("", "audio/webm"),
])
def test_decode_rejects_bad_input(payload, mime):
    """Unsupported types, broken base64 and empty audio raise TranscriptionError."""
    with pytest.raises(TranscriptionError):
        decode_audio(payload, mime)


def test_decode_rejects_oversized_audio(monkeypatch):
    """Notes over the inline limit are refused before calling Gemini."""
    monkeypatch.setattr(voice, "MAX_AUDIO_BYTES", 2)
    with pytest.raises(TranscriptionError):
        decode_audio(base64.b64encode(b"abc").decode(), "audio/webm")


@pytest.mark.asyncio
async def test_transcribe_without_key_is_user_safe():
    """Without GEMINI_API_KEY the error says what is missing, never crashes."""
    with pytest.raises(TranscriptionError) as info:
        await voice.transcribe(base64.b64encode(b"abc").decode(), "audio/webm")
    assert "GEMINI-API-KEY" in str(info.value)


@pytest.fixture
def client(monkeypatch):
    """TestClient without lifespan and a known token."""

    @asynccontextmanager
    async def no_lifespan(_app):
        """Skip engine startup."""
        yield

    monkeypatch.setattr(server.app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(server.engine, "token", TOKEN)
    with TestClient(server.app) as test_client:
        yield test_client


def test_endpoint_returns_transcript(client, monkeypatch):
    """A valid note returns the transcript."""

    async def fake_transcribe(audio_base64: str, mime_type: str) -> str:
        """Return a fixed transcript."""
        return "hola autopilot"

    monkeypatch.setattr(server, "transcribe", fake_transcribe)
    response = client.post("/api/transcribe", headers={"X-Autopilot-Token": TOKEN},
                           json={"audio_base64": base64.b64encode(b"abc").decode(), "mime_type": "audio/webm"})
    payload = response.json()
    assert response.status_code == 200 and payload["text"] == "hola autopilot"
    assert payload["voice_id"].startswith("vn_")
    replay = client.get(f"/api/voice/{payload['voice_id']}", headers={"X-Autopilot-Token": TOKEN})
    assert replay.status_code == 200
    assert base64.b64decode(replay.json()["audio_base64"]) == b"abc" and replay.json()["mime_type"] == "audio/webm"


def test_voice_ids_are_validated(client):
    """Unknown or path-like voice ids never touch the file system."""
    headers = {"X-Autopilot-Token": TOKEN}
    assert client.get("/api/voice/vn_00000000000000000000", headers=headers).status_code == 404
    assert client.get("/api/voice/..%2F..%2Fengine_token", headers=headers).status_code == 404
    assert voice.load_voice_note("../../engine_token") is None


def test_endpoint_maps_errors_to_422(client):
    """Transcription errors come back as 422 with the user-safe message."""
    response = client.post("/api/transcribe", headers={"X-Autopilot-Token": TOKEN},
                           json={"audio_base64": base64.b64encode(b"abc").decode(), "mime_type": "video/mp4"})
    assert response.status_code == 422 and "no soportado" in response.json()["detail"]


def test_endpoint_requires_token(client):
    """The transcribe route fails closed like every /api route."""
    assert client.post("/api/transcribe", json={"audio_base64": "YQ==", "mime_type": "audio/webm"}).status_code == 401
