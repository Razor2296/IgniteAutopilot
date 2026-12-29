"""Interpret payment tool responses and prepare process-specific requests and notices."""

import asyncio
import json
import re
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from backend.core.i18n import current_language, tr
from backend.core.logging_setup import get_logger
from backend.core.module_config import config_text, module_value
from backend.core.schemas import ActivityRecord, RunRequest, RunState, process_reference
from backend.processes.conciliacion_pagos.schemas import PaymentNotification
from backend.processes.conciliacion_pagos.settings import payment_settings
from backend.processes.contracts import DeliveryPolicy

if TYPE_CHECKING:
    from backend.tools.mcp_host import MCPHost

logger = get_logger("processes.conciliacion_pagos.handler")

REPORT_PATH_PATTERN = re.compile(module_value("notifier", "report_path_pattern", use_case="conciliacion_pagos"))
"""Finds reconciliation Excel paths in tool output (`Report:` / `Reporte:`)."""

BATCH_FROM_REPORT_PATTERN = re.compile(module_value("notifier", "batch_from_report_pattern", use_case="conciliacion_pagos"))
"""Batch / lote id embedded in the reconciliation workbook file name."""

BATCH_FROM_DOCUMENT_PATTERN = re.compile(module_value("notifier", "batch_from_document_pattern", use_case="conciliacion_pagos"))
"""Batch / lote id embedded in per-document result lines."""

BATCH_FROM_FLOW_PATTERN = re.compile(module_value("notifier", "batch_from_flow_pattern", use_case="conciliacion_pagos"))
"""Batch id emitted by the shared payment-flow tools."""

SUMMARY_PATTERN = re.compile(module_value("notifier", "summary_pattern", use_case="conciliacion_pagos"))
"""Captures the main reconciliation summary line and its five counts."""

SUMMARY_METRIC_KEYS = tuple(module_value("notifier", "summary_metric_keys", use_case="conciliacion_pagos"))
"""Ordered metric keys used to build the one-paragraph email summary."""

AZURE_MIRROR_PATTERN = re.compile(module_value("notifier", "azure_mirror_pattern", use_case="conciliacion_pagos"))
"""Publication state marker emitted by reconciliation tools."""

RECONCILIATION_REVIEW_PATTERN = re.compile(module_value("notifier", "reconciliation_review_pattern", use_case="conciliacion_pagos"))
"""Owner review notice emitted after saving actionable advice in Neon."""

DOCUMENT_LINE_PATTERN = re.compile(module_value("notifier", "document_line_pattern", use_case="conciliacion_pagos"))
"""Per-document result markers emitted by the reconciliation summary."""

PROMPT = config_text("prompts/conciliacion_pagos/agent.md").rstrip()
"""Instructions for interactive payment workflows."""

NOTIFICATION_MODEL = PaymentNotification
"""Model used for both immediate and delayed payment mail."""

MODULE_ID = module_value("notifier", "reconciliation_module", use_case="conciliacion_pagos")
"""Email module id for payment-reconciliation run notifications."""

TOOLS = frozenset(module_value("notifier", "reconciliation_tools", use_case="conciliacion_pagos"))
"""Tool names that mark a run for the reconciliation email template."""

OWNER_TOOLS = frozenset(module_value("agent", "owner_decision_tools"))
"""Authenticated operations whose actor comes from the trusted gateway context."""

TEST_DECISION_TOOL = module_value("agent", "test_decision_tool", use_case="conciliacion_pagos")
"""Only this operation maps an explicit denial of release to a business rejection."""

REVIEWER_QUEUE_TOOL = module_value("agent", "reviewer_queue_tool", use_case="conciliacion_pagos")
"""Read tool that lists the waiting reconciliations for the user identified in the desktop chat."""

REVIEWER_CHAT = re.compile(module_value("agent", "reviewer_chat_pattern", use_case="conciliacion_pagos"), re.IGNORECASE)
"""Chat text that starts a reconciliation review and must name the person who is deciding."""

REVIEWER_PREFIXES = tuple(module_value("agent", "reviewer_prefixes", use_case="conciliacion_pagos"))
"""Words that introduce the person who is identifying, as in 'como razor'."""


def mentioned_reviewer(text: str, aliases: list[str]) -> str:
    """Return the enrolled alias who is identifying, even if the other person's name is also mentioned."""
    prefixes = "|".join(re.escape(prefix) for prefix in REVIEWER_PREFIXES)
    identified = [alias for alias in aliases if re.search(
        rf"(?<![A-Za-z0-9_])(?:{prefixes})\s+{re.escape(alias)}(?![A-Za-z0-9_])", text, re.IGNORECASE)]
    if len(identified) == 1:
        return identified[0]
    found = [alias for alias in aliases if re.search(
        rf"(?<![A-Za-z0-9_]){re.escape(alias)}(?![A-Za-z0-9_])", text, re.IGNORECASE)]
    return found[0] if len(found) == 1 else ""


def extract_report_paths(text: str) -> list[str]:
    """Return unique reconciliation report paths mentioned in tool output."""
    found: list[str] = []
    seen: set[str] = set()
    for match in REPORT_PATH_PATTERN.findall(text or ""):
        path = match.strip().strip("`'\"")
        if path and path not in seen:
            seen.add(path)
            found.append(path)
    return found


def extract_reconciliation_summary(text: str) -> tuple[str, dict[str, int]] | None:
    """Parse the main reconciliation summary line into headline text and counts."""
    match = SUMMARY_PATTERN.search(text or "")
    if match is None or len(SUMMARY_METRIC_KEYS) != 5:
        return None
    metrics = {key: int(match.group(index)) for index, key in enumerate(SUMMARY_METRIC_KEYS, start=2)}
    return match.group(1).rstrip("."), metrics


def extract_document_lines(text: str) -> list[str]:
    """Return the per-document result lines from a reconciliation tool output."""
    return [match.group(0).strip() for match in DOCUMENT_LINE_PATTERN.finditer(text or "")]


def extract_pending_steps(text: str) -> list[str]:
    """Read only known readiness markers from a reconciliation result."""
    matches = re.findall(module_value("notifier", "pending_steps_pattern", use_case="conciliacion_pagos"), text)
    return [step for step in matches[-1].split(",") if step in ("neon", "foundry", "azure")] if matches else []


def extract_azure_mirror_status(text: str) -> str:
    """Read the final Azure SQL status from successful reconciliation tool output."""
    matches = AZURE_MIRROR_PATTERN.findall(text)
    return matches[-1] if matches else ""


def extract_reconciliation_review_notice(text: str) -> str:
    """Read the review request from a saved reconciliation tool result."""
    matches = RECONCILIATION_REVIEW_PATTERN.findall(text)
    return matches[-1] if matches else ""


def extract_batch_id(text: str = "", paths: list[str] | None = None) -> str:
    """Infer the reconciliation lote / batch id from the report path or tool output."""
    for raw in paths or []:
        match = BATCH_FROM_REPORT_PATTERN.search(Path(raw).name)
        if match:
            return match.group(1).replace("_", "-")
    flow = BATCH_FROM_FLOW_PATTERN.search(text or "")
    if flow:
        return flow.group(1)
    document = BATCH_FROM_DOCUMENT_PATTERN.search(text or "")
    if document:
        return document.group(1)
    return ""


def decision_source(tool: str) -> str | None:
    """Accept local document events and normalize the payment inbox alias."""
    if tool == "payments__process_payment_inbox":
        return "documents__process_payment_inbox"
    return tool if tool.startswith("documents__") else None


async def after_decision(host: "MCPHost", tool: str, event: dict, body: str) -> str:
    """Attempt publication only for a saved approval and report confirmed status."""
    if event.get("publish_id") and event.get("state") == "approved" and tool in (
            "documents__decide_reconciliation", "documents__approve_reconciliation_test"):
        mirror = ("mirror__publish_reconciliation_mirrors" if event.get("operational")
                  else "mirror__retry_reconciliation_test_mirror")
        if host.tool(mirror):
            try:
                reply, failed = await host.call(mirror, {"run_id": event["publish_id"], "language": event["language"]})
                event["mirrored"] = not failed and "AUTOPILOT_AZURE_MIRROR=confirmed" in reply.splitlines()
            except Exception as exc:
                logger.warning("Dashboard refresh deferred (%s)", type(exc).__name__)
    copy = event.pop("mirror_copy", None)
    if event.get("mirrored") and copy:
        body = body.replace(copy[0], copy[1], 1).replace(
            "AUTOPILOT_AZURE_MIRROR=pending", "AUTOPILOT_AZURE_MIRROR=confirmed")
    return body


def prepare_gateway(qualified: str, arguments: dict, actor: str | None) -> None:
    """Bind the gateway identity and restrict unattended execution flags."""
    if actor and qualified.startswith("documents__") and qualified in OWNER_TOOLS:
        arguments["actor"] = actor
    if qualified in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__process_payment_inbox"):
        arguments["initiator"] = actor or "mcp"
        if actor or qualified == "documents__reconcile_payments":
            arguments.pop("scheduled", None)


def decision_record(tool: str, event: dict) -> ActivityRecord | None:
    """Accept only saved transitions from the corresponding decision tools."""
    pending = event["state"] == "pending"
    review = event["review"]
    if pending:
        if tool not in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__reconcile_pending",
                        "documents__payment_flow_pass", "documents__process_payment_inbox"):
            return
    elif event.get("operational"):
        if tool != "documents__decide_reconciliation":
            return
    elif tool != ("documents__record_reconciliation_review" if review else "documents__approve_reconciliation_test"):
        return
    report = event.get("report")
    notice = PaymentNotification(
        state=RunState.WAITING_APPROVAL if pending or event["state"] == "confirming" else RunState.DONE,
        module=MODULE_ID,
        batch_id=event.get("batch_id") or "", report_sha256=event.get("report_sha256", ""),
        process_hash=event.get("process_hash", ""), process_start=event.get("started_at"),
        decision_status=event["state"], language=current_language(), advisory=review,
        answer="", actions=0, failed_actions=0, documents=event["invoices"],
        operational=event.get("operational", False), items=event.get("items", []),
        azure_mirror="" if event.get("mirrored") is None else ("confirmed" if event["mirrored"] else "pending"),
        files=[report] if report and not review and event["state"] == "approved" else [],
    )
    return ActivityRecord(
        kind="run", title=f"{tool} · {notice.decision_status}",
        meta={"process_hash": notice.process_hash, "batch_id": notice.batch_id,
              "run_id": event.get("run_id", ""), "case_id": event.get("case_id", "")},
        run_notification=notice,
    )


def schedule_times(key: str) -> list[str] | None:
    """Resolve the existing schedule key without changing deployment configuration."""
    return payment_settings().reconcile_times if key == "reconcile_times" else None


def instructions() -> str:
    """Format the case prompt with the local payment schedule."""
    return PROMPT.format(
        reconcile_times=", ".join(payment_settings().reconcile_times) or "none"
    )


async def reviewer_note(host: "MCPHost", owner_resolver: Callable | None, aliases: list[str], request: RunRequest, thread: dict) -> str:
    """Attach the verified reviewer's queue for the model. The chat transcript stays the user's words."""
    if request._from_mcp or owner_resolver is None:
        return ""
    mentioned = mentioned_reviewer(request.text, aliases)
    if not mentioned and not REVIEWER_CHAT.search(request.text):
        return ""
    reviewer = mentioned or str(thread.get("reviewer") or "")
    if not reviewer:
        return "\n\nAsk which enrolled user is reviewing before discussing a reconciliation decision."
    try:
        actor = await asyncio.to_thread(owner_resolver, reviewer)
    except (OSError, ValueError, ImportError) as exc:
        logger.warning("Desktop reviewer could not be resolved: %s", type(exc).__name__)
        actor = ""
    if not actor:
        thread.pop("reviewer", None)
        return "\n\n" + tr("reviewer_unverified", reviewer=reviewer)
    thread["reviewer"] = actor
    try:
        queue, failed = await host.call(REVIEWER_QUEUE_TOOL, {"reviewer": actor})
    except (OSError, RuntimeError, TimeoutError) as exc:
        logger.warning("Reviewer queue unavailable: %s", type(exc).__name__)
        return f"\n\nVerified reviewer: {actor}. The waiting proposals could not be loaded."
    if failed:
        return f"\n\nVerified reviewer: {actor}. The waiting proposals could not be loaded."
    return (
        f"\n\nVerified reviewer: {actor}. This is the same Ignite chat. Do not say another session is required.\n"
        f"Show only this person's proposals. If the message approves or rejects, record that decision for the proposals they named.\n"
        f"{queue}"
    )


def prepare(name: str, arguments: dict, request: RunRequest) -> bool:
    """Bind trusted identity and identify proposals that would release a payment run."""
    if name in ("documents__reconcile_payments", "documents__reconcile_flow", "documents__process_payment_inbox",
                "payments__process_payment_inbox"):
        arguments.pop("scheduled", None)
        arguments["initiator"] = request._initiator
    return name in (TEST_DECISION_TOOL, "documents__decide_reconciliation") and arguments.get("decision") == "approve"


def redirect(arguments: dict) -> tuple[dict, str]:
    """Route a free-form decision back to the authenticated client."""
    decision_data = {}
    decision_data["decision_redirect"] = {
        "reconciliation_id": arguments.get("run_id") or arguments.get("reconciliation_id"),
        "next_tool": "reconciliation_status", "decision_tool": "decide_task",
    }
    text = (
        "The proposal still requires an authenticated decision. The calling chat must check reconciliation_status "
        "and use decide_task for the exact proposal the owner selected. Do not retry this tool, start another task, "
        "ask for a second confirmation or claim that a decision was saved."
    )
    return decision_data, text


def fatal_error(name: str, result: dict) -> tuple[str, str] | None:
    """Prevent a second paid extraction when dbt is unavailable."""
    if (name == "documents__reconcile_payments" and result["is_error"]
            and "AUTOPILOT_DBT_UNAVAILABLE=true" in result["content"]):
        return result["content"].replace("AUTOPILOT_DBT_UNAVAILABLE=true", "").strip(), "Skipped because dbt needs repair."
    return None


def interpret(text: str, arguments: dict) -> tuple[dict, dict]:
    """Read the full successful response before the agent truncates it."""
    decision_data = {}
    action = {}
    report_paths = extract_report_paths(text)
    report_summary = extract_reconciliation_summary(text)
    report_documents = extract_document_lines(text)
    report_batch_id = extract_batch_id(text, report_paths)
    azure_mirror = extract_azure_mirror_status(text)
    pending_steps = extract_pending_steps(text)
    review_notice = extract_reconciliation_review_notice(text)
    if "AUTOPILOT_AWAITING_APPROVAL=true" in text:
        markers = dict(line.split("=", 1) for line in text.splitlines() if line.startswith("AUTOPILOT_") and "=" in line)
        try:
            reference = str(uuid.UUID(markers["AUTOPILOT_RECONCILIATION_ID"]))
            approval = str(uuid.UUID(markers["AUTOPILOT_APPROVAL_CALL"]))
            decision_data = {"pending_decision": {"run_id": f"proposal_{reference}", "call_id": approval},
                             "next_tool": "decide_task", "process_hash": process_reference(reference),
                             "proposal_summary": report_summary[0] if report_summary else ""}
        except (KeyError, ValueError):
            logger.info("Resolve the saved proposal through reconciliation status")
    action["email_module"] = MODULE_ID
    action["azure_mirror"] = azure_mirror
    action["pending_steps"] = pending_steps
    action["review_notice"] = review_notice
    language = arguments.get("language")
    if language in ("en", "es"):
        action["report_language"] = language
    if report_paths:
        action["report_paths"] = report_paths
    if report_summary is not None:
        action["report_summary"], action["report_metrics"] = report_summary
    if report_documents:
        action["report_documents"] = report_documents
    if report_batch_id:
        action["report_batch_id"] = report_batch_id
    return action, decision_data


def notification_fields(actions: list[dict]) -> dict:
    """Combine reports across the run, keeping the latest status for each field."""
    return dict(
        language=next((action["report_language"] for action in reversed(actions) if "report_language" in action), None),
        summary=next((action["report_summary"] for action in reversed(actions) if "report_summary" in action), ""),
        metrics=next((action["report_metrics"] for action in reversed(actions) if "report_metrics" in action), {}),
        azure_mirror=next((action["azure_mirror"] for action in reversed(actions) if "azure_mirror" in action), ""),
        pending_steps=next((action["pending_steps"] for action in reversed(actions) if "pending_steps" in action), []),
        review_notice=next((action["review_notice"] for action in reversed(actions) if action.get("review_notice")), ""),
        documents=next((action["report_documents"] for action in reversed(actions) if "report_documents" in action), []),
        batch_id=next((action["report_batch_id"] for action in reversed(actions) if action.get("report_batch_id")), ""),
        files=list(dict.fromkeys(
            path for action in actions for path in action.get("report_paths", [])
        )),
    )


def handles_schedule(step: str) -> bool:
    """Keep publication gated by a run ID even if email tool tags are overridden."""
    return step in TOOLS or step.endswith(("__publish_reconciliation_mirrors", "__reconcile_flow", "__process_payment_inbox"))


class ScheduledPass:
    """Keep batch and publication references local to a single scheduled pass."""

    def __init__(self) -> None:
        """Begin with no eligible saved proposal or publication."""
        self.batch_id = ""
        self.reconciliation_id = ""
        self.review_output = ""
        self.publication = ""

    def arguments(self, step: str) -> dict | None:
        """Skip publication until this pass yields a valid run reference."""
        publishing = step.endswith("__publish_reconciliation_mirrors")
        arguments: dict[str, Any] = {}
        if step.endswith(("__reconcile_flow", "__process_payment_inbox")):
            arguments["scheduled"] = True
        if self.batch_id and step.endswith("__reconcile_flow"):
            arguments["batch_id"] = self.batch_id
        elif publishing:
            if not self.reconciliation_id:
                logger.info("Scheduled mirror skipped: no AUTOPILOT_RECONCILIATION_ID from earlier steps")
                return None
            arguments["run_id"] = self.reconciliation_id
        return arguments

    def observe(self, step: str, output: str, succeeded: bool) -> None:
        """Remember the last eligible run, suppressing publication during approval."""
        publishing = step.endswith("__publish_reconciliation_mirrors")
        if publishing:
            self.publication = extract_azure_mirror_status(output) if succeeded else "pending"
        elif succeeded and step in TOOLS:
            self.reconciliation_id = ""
            self.publication = ""
            needs_review = (
                extract_reconciliation_review_notice(output) or extract_pending_steps(output)
                or extract_azure_mirror_status(output) == "pending"
            )
            self.review_output = output if needs_review else ""
        for line in output.splitlines():
            if line.startswith("AUTOPILOT_BATCH_ID="):
                try:
                    self.batch_id = str(uuid.UUID(line.partition("=")[2].strip()))
                except ValueError:
                    logger.warning("Scheduled intake returned an invalid batch identifier")
                continue
            if not publishing and step in TOOLS and line.startswith("AUTOPILOT_RECONCILIATION_ID="):
                try:
                    self.reconciliation_id = str(uuid.UUID(line.partition("=")[2].strip()))
                except ValueError:
                    logger.warning("Scheduled reconciliation returned an invalid run identifier")
        if "AUTOPILOT_AWAITING_APPROVAL=true" in output.splitlines():
            self.reconciliation_id = ""

    def notification(self, title: str, count: int, failed_actions: int) -> PaymentNotification | None:
        """Report partial results after any publication attempt."""
        review_output = self.review_output
        publication = self.publication
        if not review_output:
            return None
        summary, metrics = extract_reconciliation_summary(review_output) or ("", {})
        files = extract_report_paths(review_output)
        notice = extract_reconciliation_review_notice(review_output)
        pending = extract_pending_steps(review_output)
        if publication == "confirmed":
            pending = [step for step in pending if step != "azure"]
        return PaymentNotification(
            state=RunState.DONE, module=MODULE_ID, task=title, answer=notice, summary=summary,
            metrics=metrics, review_notice=notice, azure_mirror=publication or extract_azure_mirror_status(review_output),
            pending_steps=pending,
            documents=extract_document_lines(review_output), batch_id=extract_batch_id(review_output, files),
            actions=count, failed_actions=failed_actions, files=files,
        )


def suppress_summary() -> bool:
    """Use saved decisions as the only source of payment email."""
    return True


def delivery_policy(notice: PaymentNotification, meta: dict) -> DeliveryPolicy:
    """Preserve queue keys and suppress stale or duplicate payment transitions."""
    key = json.dumps([meta.get("run_id") or notice.process_hash, notice.advisory, meta.get("case_id")])
    state = notice.decision_status
    supersedes = () if state == "pending" else ("pending",) if state == "confirming" else ("pending", "confirming")
    blocked = ("approved", "rejected") + (("confirming",) if state == "pending" else ())
    return DeliveryPolicy(key, supersedes, blocked)


def apply_decision(arguments: dict, explicit: tuple[str, str], approved: bool, release: bool) -> bool:
    """Bind the verified actor and record an explicit rejection of a proposed release."""
    actor, reason = explicit
    arguments["actor"] = actor
    if approved and reason:
        arguments["reason"] = reason
    if release and not approved:
        arguments["decision"] = "reject"
        arguments["reason"] = reason or tr("owner_rejected")
        return True
    return False


def release_fields(arguments: dict) -> dict:
    """Keep the public reference used by existing approval clients."""
    return {"reconciliation_id": arguments.get("run_id")}
