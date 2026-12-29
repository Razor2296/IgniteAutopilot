"""Route configured MCP tools to their process handlers."""

import json
from typing import TYPE_CHECKING, Callable

from backend.core.logging_setup import get_logger
from backend.core.module_config import module_value
from backend.core.schemas import ActivityRecord, RunNotification, RunRequest
from backend.core.settings import get_settings
from backend.processes import conciliacion_pagos
from backend.processes.contracts import DeliveryPolicy, ProcessHandler

if TYPE_CHECKING:
    from backend.tools.mcp_host import MCPHost

logger = get_logger("processes.registry")

USE_CASES = (conciliacion_pagos,)
"""Register each package once. Its handler and email modules share a configured ID."""


def index_cases(cases: tuple) -> tuple[dict[str, ProcessHandler], dict, dict, tuple]:
    """Reject ambiguous module IDs and qualified tool names before accepting a request."""
    handlers, by_tool, renderers, gateways = {}, {}, {}, []
    for case in cases:
        handler = case.handler
        module = handler.MODULE_ID
        if module in handlers or not module:
            raise ValueError(f"Invalid or duplicate process ID: {module}")
        handlers[module] = handler
        for tool in handler.TOOLS:
            if tool in by_tool:
                raise ValueError(f"Duplicate process tool: {tool}")
            by_tool[tool] = handler
        if hasattr(case, "email"):
            renderers[module] = case.email
        if hasattr(case, "gateway"):
            gateways.append(case.gateway)
    return handlers, by_tool, renderers, tuple(gateways)


HANDLERS, BY_TOOL, EMAIL_RENDERERS, GATEWAYS = index_cases(USE_CASES)


def case_names(cases: tuple) -> dict[str, str]:
    """Resolve each registered package name independently of its public module ID."""
    return {case.handler.MODULE_ID: case.__name__.rsplit(".", 1)[-1] for case in cases}


CASE_NAMES = case_names(USE_CASES)
"""Map stable notification IDs to their registered configuration directories."""


DEFAULT_EMAIL_MODULE = module_value("notifier", "default_email_module")
"""Fallback for runs with no successful process actions."""


def hooks(name: str):
    """Yield only handlers implementing an optional capability."""
    return (handler for handler in HANDLERS.values() if hasattr(handler, name))


def instructions() -> str:
    """Compose the registered instruction fragments."""
    return "\n".join(handler.instructions() for handler in hooks("instructions"))


def schedule_times(key: str) -> list[str]:
    """Resolve named process schedules and shared settings."""
    for handler in hooks("schedule_times"):
        times = handler.schedule_times(key)
        if times is not None:
            return times
    return getattr(get_settings(), key, [])


async def reviewer_note(host: "MCPHost", resolver: Callable | None, aliases: list[str], request: RunRequest, thread: dict) -> str:
    """Let registered processes provide verified reviewer context."""
    return "".join([await handler.reviewer_note(host, resolver, aliases, request, thread) for handler in hooks("reviewer_note")])


def is_reviewer_queue(name: str) -> bool:
    """Bind the authenticated reviewer even when a tool is omitted from the mail list."""
    return any(name == handler.REVIEWER_QUEUE_TOOL for handler in hooks("REVIEWER_QUEUE_TOOL"))


def prepare(name: str, arguments: dict, request: RunRequest) -> bool:
    """Bind trusted arguments independently of configurable email tool membership."""
    release = False
    for handler in hooks("prepare"):
        release = handler.prepare(name, arguments, request) or release
    return release


def fatal_error(name: str, result: dict) -> tuple[str, str] | None:
    """Return a stop reason and a message for skipped tool calls."""
    for handler in hooks("fatal_error"):
        failure = handler.fatal_error(name, result)
        if failure:
            return failure
    return None


def decision_source(tool: str) -> tuple | None:
    """Resolve local decision events independently of email tool tags."""
    for handler in hooks("decision_source"):
        source = handler.decision_source(tool)
        if source:
            return handler, source
    return None


def prepare_gateway(qualified: str, arguments: dict, actor: str | None) -> None:
    """Apply trusted process arguments before forwarding a gateway call."""
    for handler in hooks("prepare_gateway"):
        handler.prepare_gateway(qualified, arguments, actor)


def decision_record(tool: str, event: dict) -> ActivityRecord | None:
    """Validate the originating tool independently of email classification."""
    for handler in hooks("decision_record"):
        record = handler.decision_record(tool, event)
        if record:
            return record
    return None


def notification_fields(actions: list[dict]) -> dict:
    """Select the most recent successful process in a mixed run."""
    for action in reversed(actions):
        module = action.get("email_module")
        if module in EMAIL_RENDERERS and hasattr(HANDLERS[module], "notification_fields"):
            selected = [item for item in actions if item.get("email_module") == module]
            return {"module": module, **HANDLERS[module].notification_fields(selected)}
    return {"module": DEFAULT_EMAIL_MODULE}


def scheduled_passes(steps: list[str]) -> dict:
    """Share one fresh handler instance across related steps in this schedule."""
    passes = {}
    for handler in hooks("handles_schedule"):
        selected = [step for step in steps if handler.handles_schedule(step)]
        if selected:
            process = handler.ScheduledPass()
            passes.update(dict.fromkeys(selected, process))
    return passes


def visible_output(text: str) -> str:
    """Keep protocol metadata out of user-facing output."""
    return "\n".join(line for line in text.splitlines() if not line.startswith("AUTOPILOT_"))


def notification(**fields) -> RunNotification:
    """Rehydrate flat queued payloads with the selected process schema."""
    handler = HANDLERS.get(fields.get("module"))
    model = getattr(handler, "NOTIFICATION_MODEL", RunNotification)
    return model.model_validate(fields)


def notification_for_module(module: str, notice: RunNotification) -> RunNotification:
    """Normalize legacy or inferred summaries before using a typed email renderer."""
    model = getattr(HANDLERS.get(module), "NOTIFICATION_MODEL", RunNotification)
    return notice if isinstance(notice, model) else model.model_validate(notice.model_dump())


def delivery_policy(notice: RunNotification, meta: dict) -> DeliveryPolicy:
    """Allow each case to define suppression rules and stable queue identity."""
    handler = HANDLERS.get(notice.module)
    if hasattr(handler, "delivery_policy"):
        return handler.delivery_policy(notice, meta)
    return DeliveryPolicy(json.dumps([notice.module, notice.process_hash]))


def gateway_callbacks(host: "MCPHost") -> dict:
    """Collect process MCP operations for the current engine."""
    callbacks = {}
    for gateway in GATEWAYS:
        for name, callback in gateway.callbacks(host).items():
            if name in callbacks or name in ("start_task", "upload_file", "list_tasks", "get_task", "decide_task", "cancel_task"):
                raise ValueError(f"Duplicate MCP operation: {name}")
            callbacks[name] = callback
    return callbacks


def saved_gateway(reference: str, desktop: bool = False):
    """Select the gateway that owns this durable task reference."""
    return next((gateway for gateway in GATEWAYS if gateway.handles(reference, desktop)), None)


def requires_owner(name: str) -> bool:
    """Check which live calls require verified desktop identity."""
    return any(gateway.requires_owner(name) for gateway in GATEWAYS)


def gateway_error(name: str, arguments: dict) -> str:
    """Find a public, localized process error when available."""
    return next((message for gateway in GATEWAYS if (message := gateway.error_message(name, arguments))), "")


def suppress_summary(name: str) -> bool:
    """Suppress independent alerts only for processes with a dedicated delivery path."""
    handler = BY_TOOL.get(name)
    return hasattr(handler, "suppress_summary") and handler.suppress_summary()
