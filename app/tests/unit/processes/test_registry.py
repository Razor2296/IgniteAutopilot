"""Registration, notification selection and dependency boundaries."""

import ast
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.core.module_config import module_value
from backend.processes import registry

logger = logging.getLogger(__name__)


def test_registered_tools_have_one_handler_and_a_mail_template():
    """Catch overlapping process registrations and missing templates."""
    assert len(registry.USE_CASES) == len(registry.HANDLERS)
    assert sum(len(handler.TOOLS) for handler in registry.HANDLERS.values()) == len(registry.BY_TOOL)
    assert registry.EMAIL_RENDERERS.keys() <= registry.HANDLERS.keys()
    for module in registry.EMAIL_RENDERERS:
        assert module_value("notifier", "email_modules")[module]["template"]


def test_use_cases_follow_the_package_layout():
    """Every case owns its handler, email content and matching tests."""
    root = Path(registry.__file__).parent
    assert {p.name for p in root.glob("*.py")} == {"__init__.py", "registry.py", "contracts.py"}
    packages = {p.parent.name for p in root.glob("*/__init__.py")}
    assert packages == {case.__name__.split(".")[-1] for case in registry.USE_CASES}
    for case in registry.USE_CASES:
        name = case.__name__.split(".")[-1]
        assert hasattr(case, "handler")
        for role in ("handler", "email", "gateway"):
            if not hasattr(case, role):
                continue
            assert getattr(case, role).__name__ == f"{case.__name__}.{role}"
            assert (Path(__file__).parent / name / f"test_{role}.py").is_file()


def test_generic_engine_delegates_process_interpretation():
    """Engine orchestration must not depend on individual payment tools or wire markers."""
    backend = Path(__file__).resolve().parents[3] / "backend"
    for relative in ("processors/agent.py", "integrations/watchers.py", "integrations/scheduler.py",
                     "integrations/activity.py", "integrations/notifier.py", "tools/mcp_host.py"):
        tree = ast.parse((backend / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module == "backend.processes":
                    assert all(alias.name == "registry" for alias in node.names), relative
                elif (node.module or "").startswith("backend.processes."):
                    assert node.module == "backend.processes.registry", relative
            if isinstance(node, ast.Import):
                assert all(not alias.name.startswith("backend.processes.") or alias.name == "backend.processes.registry"
                           for alias in node.names), relative
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not any(tool in node.value for tool in registry.BY_TOOL), relative
                assert "AUTOPILOT_RECONCILIATION_ID" not in node.value, relative
                assert "AUTOPILOT_BATCH_ID" not in node.value, relative


def test_core_does_not_import_higher_layers():
    """Bootstrap and shared contracts must remain usable without engine integrations."""
    for path in (Path(__file__).resolve().parents[3] / "backend/core").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("backend."):
                assert node.module.startswith("backend.core"), path


@pytest.mark.asyncio
async def test_minimal_process_can_run_without_payment_features(monkeypatch):
    """A handler-only case needs no reviewer, schedule, prompt, email renderer or gateway."""
    handler = SimpleNamespace(MODULE_ID="example", TOOLS={"example__read"},
                              interpret=lambda text, arguments: ({"value": text}, {}))
    case = SimpleNamespace(handler=handler)
    handlers, tools, renderers, gateways = registry.index_cases((case,))
    monkeypatch.setattr(registry, "HANDLERS", handlers)
    monkeypatch.setattr(registry, "BY_TOOL", tools)
    monkeypatch.setattr(registry, "EMAIL_RENDERERS", renderers)
    monkeypatch.setattr(registry, "GATEWAYS", gateways)
    assert tools["example__read"].interpret("ok", {}) == ({"value": "ok"}, {})
    assert not registry.suppress_summary("example__read")
    assert registry.instructions() == ""
    assert registry.scheduled_passes(["example__read"]) == {}
    assert registry.gateway_callbacks(None) == {}
    assert await registry.reviewer_note(None, None, [], None, {}) == ""
    assert not registry.prepare("example__read", {}, None)
    assert registry.notification_fields([]) == {"module": registry.DEFAULT_EMAIL_MODULE}
    with pytest.raises(ValueError):
        registry.index_cases((case, case))
    with pytest.raises(ValueError):
        registry.index_cases((case, SimpleNamespace(handler=SimpleNamespace(MODULE_ID="other", TOOLS=handler.TOOLS))))
