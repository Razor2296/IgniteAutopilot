"""MCP gateway config policy: OAuth/Bearer constants come from app/config, not local literals."""

import ast
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

import backend.tools.mcp_gateway as mcp_gateway

logger = logging.getLogger(__name__)

GATEWAY_CONFIG_CONSTANTS = ("AUTHORIZATION_HEADER", "OAUTH_PATH_MARKERS", "OAUTH_NOT_SUPPORTED")
"""Names that must read `module_value` and must not hold local literal data in mcp_gateway.py."""


def test_mcp_gateway_oauth_auth_constants_are_not_local_literals():
    """AUTHORIZATION_HEADER, OAUTH_PATH_MARKERS and OAUTH_NOT_SUPPORTED must load from modules.json."""
    source_path = Path(mcp_gateway.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    assignments: dict[str, ast.AST] = {}
    for node in tree.body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
        if isinstance(target, ast.Name) and target.id in GATEWAY_CONFIG_CONSTANTS:
            assignments[target.id] = node.value

    missing = [name for name in GATEWAY_CONFIG_CONSTANTS if name not in assignments]
    assert not missing, f"mcp_gateway.py must define {missing} as module-level constants"

    offenders = []
    for name, value in assignments.items():
        reads_config = any(
            isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id == "module_value"
            for child in ast.walk(value)
        )
        is_literal = isinstance(value, (ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict))
        if is_literal or not reads_config:
            offenders.append(name)
        assert getattr(mcp_gateway, name) is not None, f"{name} must be importable from mcp_gateway"

    assert not offenders, (
        f"mcp_gateway.py must not define {offenders} as local literals; "
        "read them with module_value from app/config/modules.json"
    )
    assert mcp_gateway.AUTHORIZATION_HEADER == b"authorization"
    assert "/.well-known/" in mcp_gateway.OAUTH_PATH_MARKERS
    assert isinstance(mcp_gateway.OAUTH_NOT_SUPPORTED.get("error"), str)


@pytest.mark.asyncio
async def test_status_gateway_has_friendly_empty_and_error_messages(monkeypatch):
    """Keep the structured run list and suppress internal exceptions."""
    server = Mock()
    monkeypatch.setattr(mcp_gateway, "Server", server)
    handler = Mock(side_effect=[{"runs": []}, RuntimeError("internal failure")])
    gateway = mcp_gateway.MCPGateway(Mock(), [], lambda: "", {"reconciliation_status": handler})
    gateway._agent_server()
    call = server.call_args.kwargs["on_call_tool"]
    request = mcp_gateway.types.CallToolRequestParams(name="reconciliation_status", arguments={"language": "es"})
    empty = await call(None, request)
    assert "No encontramos" in empty.content[0].text and '"runs": []' in empty.content[0].text
    failure = await call(None, request)
    assert failure.model_dump(by_alias=True)["isError"] and "No pudimos consultar" in failure.content[0].text
    assert "RuntimeError" not in failure.content[0].text
