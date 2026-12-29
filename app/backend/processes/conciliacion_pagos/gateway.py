"""Payment history and authenticated decisions for the desktop and MCP gateway."""

import json
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from mcp import types

from backend.core.i18n import current_language, tr, tr_language
from backend.core.logging_setup import get_logger
from backend.core.schemas import MCPDecideTaskRequest, RunState

if TYPE_CHECKING:
    from backend.tools.mcp_host import MCPHost

logger = get_logger(__name__)


def tools() -> list[types.Tool]:
    """Expose read-only history without granting decision authority."""
    return [
        types.Tool(
            name="reconciliation_status",
            description="Read saved results from Neon (no live agent session required). After a restart or from a new chat, "
                        "pass pending_only or a reconciliation_id, show the proposal, and use pending_decision with "
                        "decide_task only after the owner explicitly decides. For operational recommendations "
                        "select the exact case from pending_decisions and supply the owner's reason. "
                        "Never repeat the reconciliation.",
            inputSchema={"type": "object", "properties": {
                "reconciliation_id": {"type": "string", "format": "uuid"},
                "language": {"type": "string", "enum": ["es", "en"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                "pending_only": {"type": "boolean", "default": False,
                                 "description": "Only proposals or recommendations still awaiting an owner decision."},
            }, "additionalProperties": False},
            annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
        ),
    ]


def callbacks(host: "MCPHost") -> dict:
    """Bind status to the same MCP host as interactive runs."""
    return {"reconciliation_status": partial(status, host)}


def format_result(name: str, arguments: dict, result: Any) -> Any:
    """Explain empty status responses in the requested language."""
    if name == "reconciliation_status" and not result["runs"]:
        language = arguments.get("language") or current_language()
        result = {"message": tr_language(language, "reconciliation_empty"), **result}
    return result


def error_message(name: str, arguments: dict) -> str:
    """Translate failures for payment history and durable proposals."""
    if name == "reconciliation_status":
        return tr_language(arguments.get("language") or current_language(), "reconciliation_unavailable")
    if name == "decide_task" and handles(str(arguments.get("run_id", ""))):
        return tr("reconciliation_unavailable")
    return ""


def handles(reference: str, desktop: bool = False) -> bool:
    """Desktop cards support proposals, while chat also supports review cases."""
    return reference.startswith("proposal_") or (not desktop and reference.startswith("review_"))


def requires_owner(name: str) -> bool:
    """Verify local identity for live release calls."""
    return name in ("documents__decide_reconciliation", "documents__approve_reconciliation_test")


async def status(host: "MCPHost", arguments: dict[str, Any]) -> dict:
    """Read the shared Documents history through the existing MCP host.

    Raises:
        RuntimeError: The Documents connector could not read the history.
        ValueError: The connector returned malformed JSON.
    """
    text, is_error = await host.call("documents__reconciliation_status", arguments)
    if is_error:
        raise RuntimeError("Reconciliation history could not be read.")
    return {"runs": json.loads(text)}


def _proposal_view(row: dict) -> dict:
    """Describe a durable business decision without reconstructing an agent session."""
    if row.get("pending_decisions"):
        return {"run_id": f"review_{row['id']}", "reconciliation_id": str(row["id"]),
                "state": RunState.WAITING_APPROVAL.value, "pending_decisions": row["pending_decisions"],
                "pending_calls": [item["call_id"] for item in row["pending_decisions"]],
                "review_cases": row["review_cases"], "started_at": row["started_at"]}
    return {"run_id": f"proposal_{row['id']}", "reconciliation_id": str(row["id"]),
            "pending_decision": row.get("pending_decision"), "items": row.get("decision_items") or [],
            "first_approver": row.get("first_approver"), "approval_level": row.get("approval_level"),
            "is_test": row.get("is_test"), "process_hash": row.get("process_hash"),
            "batch_id": row.get("batch_id"), "process_start": row.get("process_start") or row["started_at"],
            "state": RunState.WAITING_APPROVAL.value if row.get("approval_call") else row["status"],
            "pending_calls": [row["approval_call"]] if row.get("approval_call") else [],
            "message": row["message"], "started_at": row["started_at"]}


async def list_saved(host: "MCPHost") -> list[dict]:
    """Include both approval cards and recommendations after a restart."""
    history = await status(host, {"pending_only": True, "limit": 20})
    return [_proposal_view(row) for row in history["runs"] if row.get("pending_decision") or row.get("pending_decisions")]


async def get_saved(host: "MCPHost", reference: str) -> dict:
    """Read a saved proposal or review without executing it."""
    if reference.startswith("review_"):
        history = await status(host, {"reconciliation_id": reference.removeprefix("review_")})
        if len(history["runs"]) != 1 or not history["runs"][0].get("pending_decisions"):
            raise ValueError("No pending recommendations")
        return {**_proposal_view(history["runs"][0]), "events": []}
    if reference.startswith("proposal_"):
        history = await status(host, {"reconciliation_id": reference.removeprefix("proposal_")})
        if len(history["runs"]) != 1 or not (history["runs"][0].get("is_test") or history["runs"][0].get("approval_call")
                                             or history["runs"][0].get("owner_decision")):
            raise ValueError("Unknown proposal")
        return {**_proposal_view(history["runs"][0]), "events": []}
    raise ValueError("Unknown payment reference")


async def decide_saved(host: "MCPHost", decision: MCPDecideTaskRequest, actor: str) -> dict:
    """Resolve only the persisted proposal returned by status, never replay an old agent tool."""
    reference = decision.run_id.partition("_")[2]
    history = await status(host, {"reconciliation_id": reference})
    rows = history["runs"]
    expected = {"run_id": decision.run_id, "call_id": decision.call_id}
    if decision.run_id.startswith("review_"):
        if (len(rows) != 1 or rows[0].get("is_test") or expected not in rows[0].get("pending_decisions", [])
                or not decision.reason.strip()):
            raise ValueError("Expected a pending recommendation and owner reason")
        _, error = await host.call("documents__record_reconciliation_review", {
            "reconciliation_id": reference, "case_id": decision.call_id, "reason": decision.reason.strip(), "actor": actor,
            "decision": "approve" if decision.approved else "reject",
        })
        if error:
            raise RuntimeError("Recommendation could not be decided")
        return {**expected, "approved": decision.approved, "state": "done", "reconciliation_id": reference,
                "recommendation_only": True}
    if len(rows) != 1 or rows[0].get("pending_decision") != expected or str(rows[0]["id"]) != reference:
        raise ValueError("no pending proposal")
    if not decision.reason.strip():
        raise ValueError("A payment decision requires a reason")
    test = rows[0]["is_test"]
    tool = "documents__approve_reconciliation_test" if test else "documents__decide_reconciliation"
    result, error = await host.call(tool, {
        "call_id": decision.call_id,
        "run_id": reference, "actor": actor, "decision": "approve" if decision.approved else "reject",
        "reason": decision.reason.strip(),
    })
    if error:
        raise RuntimeError("Saved proposal could not be decided")
    confirming = "AUTOPILOT_CONFIRMATION_REQUIRED=true" in result.splitlines()
    return {**expected, "approved": decision.approved, "decision_recorded": True,
            "state": RunState.WAITING_APPROVAL.value if confirming else ("done" if decision.approved else "failed"),
            "confirmation_required": confirming, "message": result.splitlines()[0], "reconciliation_id": reference}


def add_routes(router, engine) -> None:
    """Attach payment routes to the token-protected API router."""
    @router.get("/api/reconciliations/pending")
    async def pending_reconciliations() -> dict:
        """List saved proposals for the desktop without starting a new task."""
        try:
            history = await status(engine.host, {"pending_only": True, "limit": 20})
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=tr("reconciliation_unavailable")) from exc
        return {"proposals": [_proposal_view(row) for row in history["runs"] if row.get("pending_decision")]}
