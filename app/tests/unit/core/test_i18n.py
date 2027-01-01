"""English/Spanish engine messages: parity, profile language, installer marker, in-app switch and the agent."""

import logging
import re
from contextlib import asynccontextmanager

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient

from backend.core import i18n, settings
from backend.core.runtime import data_dir
from backend.core.schemas import Risk, RunRequest
from backend.processors.agent import AgentRunner, approval_label
from backend.processors.brains import BrainReply
from backend.processors.runs import Run, RunStore, ThreadStore
from server import main as server

logger = logging.getLogger(__name__)

TOKEN = "t" * 43
"""Engine token used by the route tests."""


def use_language(monkeypatch, language: str) -> None:
    """Point the profile at `language` and drop cached settings."""
    monkeypatch.setenv("AUTOPILOT_LANGUAGE", language)
    settings.get_settings.cache_clear()


def test_both_languages_have_the_same_messages_and_placeholders():
    """Every message exists in English and Spanish with the same {placeholders}."""
    en, es = i18n.MESSAGES["en"], i18n.MESSAGES["es"]
    assert set(en) == set(es)
    for key in en:
        assert set(re.findall(r"\{(\w+)", en[key])) == set(re.findall(r"\{(\w+)", es[key])), key


def test_tr_follows_the_profile_language(monkeypatch):
    """English and Spanish installs get their own text; unsupported languages fall back to English."""
    use_language(monkeypatch, "en")
    assert i18n.tr("alert_ram", percent=93.4) == "RAM at 93%"
    assert approval_label(False, False, Risk.READ, "ok") == "automatic"
    use_language(monkeypatch, "es")
    assert i18n.tr("alert_ram", percent=93.4) == "RAM al 93%"
    use_language(monkeypatch, "fr")
    assert i18n.current_language() == "en" and i18n.tr("unknown_key") == "unknown_key"


def test_set_language_persists_in_the_user_env(monkeypatch):
    """The in-app switch writes AUTOPILOT_LANGUAGE to the user .env and applies it at once."""
    use_language(monkeypatch, "es")
    (data_dir() / ".env").write_text("AUTOPILOT_USER_NAME=Julián\n", encoding="utf-8")
    assert i18n.set_language("en") == "en"
    saved = dotenv_values(data_dir() / ".env")
    assert saved["AUTOPILOT_LANGUAGE"] == "en" and saved["AUTOPILOT_USER_NAME"] == "Julián"
    assert settings.get_settings().profile.language == "en"
    with pytest.raises(ValueError):
        i18n.set_language("fr")


def test_installer_language_is_applied_once(monkeypatch):
    """The installer's marker sets the language over an older .env value, then disappears."""
    monkeypatch.delenv("AUTOPILOT_LANGUAGE", raising=False)
    (data_dir() / ".env").write_text("AUTOPILOT_LANGUAGE=es\n", encoding="utf-8")
    (data_dir() / settings.INSTALL_LANGUAGE_FILE).write_text("en", encoding="ascii")
    settings.get_settings.cache_clear()
    assert settings.get_settings().profile.language == "en"
    assert not (data_dir() / settings.INSTALL_LANGUAGE_FILE).exists()
    assert dotenv_values(data_dir() / ".env")["AUTOPILOT_LANGUAGE"] == "en"


def test_installer_marker_with_garbage_is_ignored(monkeypatch):
    """An unknown value never becomes the language; the marker is still removed."""
    use_language(monkeypatch, "es")
    (data_dir() / settings.INSTALL_LANGUAGE_FILE).write_text("klingon", encoding="ascii")
    settings.get_settings.cache_clear()
    assert settings.get_settings().profile.language == "es"
    assert not (data_dir() / settings.INSTALL_LANGUAGE_FILE).exists()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with the real routes but no lifespan."""

    @asynccontextmanager
    async def no_lifespan(_app):
        """Skip engine startup."""
        yield

    monkeypatch.setattr(server.app.router, "lifespan_context", no_lifespan)
    monkeypatch.setattr(server.engine, "token", TOKEN)
    monkeypatch.setattr(server.engine, "runs", RunStore(), raising=False)
    monkeypatch.setattr(server.engine, "threads", ThreadStore(tmp_path / "threads"), raising=False)
    with TestClient(server.app) as test_client:
        yield test_client


def test_language_route(client, monkeypatch):
    """POST /api/language switches the profile; other languages are rejected by the schema."""
    use_language(monkeypatch, "es")
    headers = {"X-Autopilot-Token": TOKEN}
    response = client.post("/api/language", json={"language": "en"}, headers=headers)
    assert response.status_code == 200 and response.json()["profile"]["language"] == "en"
    assert client.post("/api/language", json={"language": "fr"}, headers=headers).status_code == 422
    assert client.post("/api/language", json={"language": "en"}).status_code == 401


class StepsBrain:
    """Brain double that keeps asking for a tool so the run hits max_steps."""

    async def step(self, model, system, tools, messages, max_tokens):
        """Always request one more tool call."""
        return BrainReply([{"type": "tool_use", "id": f"c{len(messages)}", "name": "x__y", "input": {}}], "tool_use")


class OneTool:
    """MCP host double with one read tool."""

    tools: dict = {}

    def claude_tools(self) -> list[dict]:
        """One tool."""
        return [{"name": "x__y", "description": "", "input_schema": {"type": "object"}}]

    def tool(self, name):
        """No metadata."""
        return None

    def risk_of(self, name) -> Risk:
        """Read-only."""
        return Risk.READ

    async def call(self, name, arguments):
        """Canned result."""
        return "ok", False


@pytest.mark.asyncio
async def test_agent_messages_follow_the_language(tmp_path, monkeypatch):
    """The 'stopped after N steps' message reaches the window in the profile language."""
    use_language(monkeypatch, "en")
    monkeypatch.setenv("AUTOPILOT_MAX_STEPS", "1")
    settings.get_settings.cache_clear()
    runner = AgentRunner(OneTool(), ThreadStore(tmp_path / "threads"), activity=None, memory=None, brain_factory=lambda _p: StepsBrain())
    run = Run("thr_lang01")
    await runner.execute(run, RunRequest(text="loop"))
    texts = [event.data.get("text") for event in run.events if event.type.value == "assistant_text"]
    assert "I stopped after 1 steps. Tell me if I should continue." in texts
    assert run.state.value == "failed"
