"""Runs (events, approvals, cancel) and the on-disk thread store."""

import asyncio
import logging
import time

import pytest

from backend.core.schemas import EventType, RunState
from backend.processors.runs import Run, RunStore, ThreadStore, is_safe_id

logger = logging.getLogger(__name__)


def test_safe_ids():
    """Only short alphanumeric ids may become file names."""
    assert is_safe_id("thr_abc123")
    assert not is_safe_id("../etc/passwd")
    assert not is_safe_id("a b c d e f")
    assert not is_safe_id("")


@pytest.mark.asyncio
async def test_events_are_ordered_and_long_poll_wakes():
    """wait_events returns new events as soon as they are emitted."""
    run = Run("thr_test01")
    waiter = asyncio.create_task(run.wait_events(0, timeout=5))
    await asyncio.sleep(0.05)
    run.emit(EventType.STATUS, text="thinking")
    events = await waiter
    assert [event.seq for event in events] == [0]
    run.emit(EventType.DONE, state="done")
    run.state = RunState.DONE
    assert [event.type for event in await run.wait_events(1, timeout=0.1)] == [EventType.DONE]


@pytest.mark.asyncio
async def test_approval_resolves_and_unknown_call_is_rejected():
    """resolve_approval unblocks the run; answering a call nobody waits for returns False."""
    run = Run("thr_test02")
    pending = asyncio.create_task(run.request_approval("call_1", timeout=5))
    await asyncio.sleep(0.05)
    assert run.state is RunState.WAITING_APPROVAL
    assert run.resolve_approval("call_1", True)
    assert await pending is True
    assert run.state is RunState.RUNNING
    assert not run.resolve_approval("call_1", True)


@pytest.mark.asyncio
async def test_approval_timeout_denies():
    """No answer within the timeout means denied."""
    run = Run("thr_test03")
    assert await run.request_approval("call_x", timeout=0.05) is False
    assert not run.resolve_approval("call_x", True)
    with pytest.raises(ValueError):
        await run.request_approval("call_x", timeout=0.05)


@pytest.mark.asyncio
async def test_cancel_denies_pending_approvals():
    """Cancelling a run answers every pending approval with False."""
    run = Run("thr_test04")
    pending = asyncio.create_task(run.request_approval("call_2", timeout=5))
    await asyncio.sleep(0.05)
    run.cancel()
    assert await pending is False
    assert run.cancelled


def test_thread_store_roundtrip_and_listing(tmp_path):
    """Threads persist, get a title from the first message and list newest first."""
    store = ThreadStore(tmp_path / "threads")
    thread = store.load("thr_aaaaaa")
    thread["transcript"].append({"role": "user", "text": "Ordena mis descargas"})
    store.save(thread)
    time.sleep(0.02)
    second = store.load("thr_bbbbbb")
    second["transcript"].append({"role": "user", "text": "Revisa mi correo"})
    store.save(second)
    headers = store.list()
    assert [h["id"] for h in headers] == ["thr_bbbbbb", "thr_aaaaaa"]
    assert store.load("thr_aaaaaa")["title"] == "Ordena mis descargas"
    assert store.delete("thr_aaaaaa") and not store.delete("thr_aaaaaa")


def test_thread_store_rejects_unsafe_ids(tmp_path):
    """Path-like ids never reach the file system."""
    store = ThreadStore(tmp_path / "threads")
    with pytest.raises(ValueError):
        store.load("../../evil")


def test_run_retention_keeps_active_and_waiting(monkeypatch):
    """Eviction cannot discard an active task, a pending prompt or the latest finished run."""
    monkeypatch.setattr("backend.processors.runs.FINISHED_RUN_LIMIT", 1)
    store = RunStore()
    active = store.create("thr_active")
    waiting = store.create("thr_waiting")
    waiting.state = RunState.WAITING_APPROVAL
    old = store.create("thr_finished")
    old.state = RunState.DONE
    recent = store.create("thr_recent")
    recent.state = RunState.FAILED
    store.create("thr_next")
    assert store.get(old.run_id) is None
    assert all(store.get(run.run_id) is run for run in (active, waiting, recent))


@pytest.mark.parametrize("body", ["{", "null", "[]", '{"id":"thr_broken","messages":[],"transcript":[null]}'])
def test_bad_thread_never_overwritten(tmp_path, body):
    """Do not substitute an empty conversation for an unreadable one."""
    store = ThreadStore(tmp_path)
    path = tmp_path / "thr_broken.json"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError):
        store.load("thr_broken")
    assert not store.list() and path.read_text(encoding="utf-8") == body
