import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import sqlite3
import threading

import pytest

from squire_overlay.store import Store
from test_runtime import event


def test_background_execution_requires_exact_claim_at_head_without_blocker(scope):
    store = Store(scope.database)
    store.accept([event(scope), event(scope, "two")], scope)
    assert store.claim()["event_id"] == "one"
    assert store.claim_control(lambda incoming: incoming["event_id"] == "two")["event_id"] == "two"
    assert store.execution_allowed("one", require_head=True)
    assert store.execution_allowed("two")
    assert not store.execution_allowed("two", require_head=True)
    store.finish("one", False)
    assert not store.execution_allowed("two", require_head=True)
    assert store.resolve("one")
    assert store.execution_allowed("two", require_head=True)
    store.finish("two", True)
    assert not store.execution_allowed("two", require_head=True)


def test_terminal_no_tool_failure_records_one_durable_notice_and_continues_fifo(scope, caplog):
    store = Store(scope.database)
    event_id = "opaque-fixture-id"
    store.accept([event(scope, event_id), event(scope, "two"), event(scope, "three")], scope)
    assert store.claim()["event_id"] == event_id
    assert store.execution_allowed(event_id) and not store.execution_allowed("two")

    def finish():
        return store.finish(event_id, False, terminal_failure=True, reason="gateway_handler_failed")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(finish)
        duplicate = pool.submit(finish)
        assert {first.result(), duplicate.result()} == {"failed", None}

    restarted = Store(scope.database)
    assert restarted.recover() == []
    assert not restarted.execution_allowed(event_id)
    assert not restarted.resolve(event_id)
    assert restarted.finish(event_id, True) is None
    event_ref = hashlib.sha256(event_id.encode()).hexdigest()[:16]
    assert caplog.text.count(f"Squire turn failed: event_ref={event_ref}") == 1
    assert event_id not in caplog.text
    with restarted.db() as db:
        assert tuple(db.execute("SELECT state,failure FROM inbox WHERE event_id=?", (event_id,)).fetchone()) == (
            "failed", "gateway_handler_failed",
        )
        queued = db.execute("SELECT response_key,payload FROM outbox").fetchall()
    assert len(queued) == 1 and queued[0]["response_key"] == f"failed:{event_id}"
    notice = json.loads(queued[0]["payload"])
    assert notice["cause_event_id"] == event_id and notice["_expires_at"] is None
    assert notice["conversation_id"] == scope.conversation_id and "Hello" not in notice["text"]
    assert restarted.claim()["event_id"] == "two"
    restarted.finish("two", True)
    assert restarted.claim()["event_id"] == "three"


@pytest.mark.parametrize("skip_notice", ["expired", "already delivered"])
def test_terminal_failure_without_a_second_notice(scope, monkeypatch, skip_notice):
    monkeypatch.setattr("squire_overlay.store.time.time", lambda: 1000)
    original = event(scope)
    if skip_notice == "expired":
        original["payload"]["expires_at"] = 999
    store = Store(scope.database)
    store.accept([original, event(scope, "two")], scope)
    store.claim()
    assert store.finish("one", False, terminal_failure=True, notify_failure=skip_notice == "expired") == "failed"
    assert store.outbox() is None
    assert store.claim()["event_id"] == "two"


@pytest.mark.parametrize("failure", ["tool running", "tool finished", "unknown completion", "process crash"])
def test_ambiguous_turn_remains_fenced_even_if_no_model_replay_is_possible(scope, failure):
    store = Store(scope.database)
    store.accept([event(scope), event(scope, "two")], scope)
    store.claim()
    if failure.startswith("tool"):
        assert store.tool_start("terminal", {}, "call", event_id="one")
        if failure == "tool finished":
            store.tool_finish("terminal", {}, "call", event_id="one")
    if failure == "process crash":
        assert store.recover() == ["one"]
    else:
        assert store.finish("one", False, terminal_failure=failure.startswith("tool")) == "uncertain"
    assert Store(scope.database).finish("one", False, terminal_failure=True) is None
    assert store.claim() is None
    assert store.outbox()["response_key"] == "blocked:two"


def test_terminal_state_rolls_back_when_notice_cannot_be_recorded(scope, monkeypatch):
    store = Store(scope.database)
    store.accept([event(scope), event(scope, "two")], scope)
    store.claim()

    def unavailable(*args):
        raise sqlite3.OperationalError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_queue_event_notice", unavailable)
        with pytest.raises(sqlite3.OperationalError):
            store.finish("one", False, terminal_failure=True)
    assert store.claim() is None and store.outbox() is None
    assert store.finish("one", False, terminal_failure=True) == "failed"
    assert store.outbox()["response_key"] == "failed:one"


@pytest.mark.asyncio
async def test_pinned_pre_tool_hook_records_only_current_turn_and_blocks_on_storage_error(hermes, scope, monkeypatch):
    from gateway.config import PlatformConfig
    from hermes_cli.plugins import get_pre_tool_call_directive
    from squire_overlay.adapter import SquireAdapter, _current_event

    adapter = SquireAdapter(PlatformConfig())
    store = adapter.store
    store.accept([event(scope), event(scope, "two")], scope)
    message = adapter._message_event(store.claim())

    async def directive(call_id):
        action, _ = await asyncio.to_thread(get_pre_tool_call_directive, "memory", {}, tool_call_id=call_id)
        return action

    assert await directive("unrelated-cron") is None
    token = _current_event.set(message)
    try:
        def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("simulated ledger failure")

        with monkeypatch.context() as patch:
            patch.setattr(Store, "tool_start", unavailable)
            assert await directive("unrecorded") == "block"
        assert store.finish("one", False, terminal_failure=True) == "failed"
        assert store.claim()["event_id"] == "two"
        assert await directive("late-tool") == "block"
    finally:
        _current_event.reset(token)
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tools").fetchone()[0] == 0

    token = _current_event.set(adapter._message_event(event(scope, "two")))
    try:
        assert await directive("current-tool") is None
    finally:
        _current_event.reset(token)
    with store.db() as db:
        assert db.execute("SELECT event_id FROM tools").fetchone()[0] == "two"


@pytest.mark.asyncio
async def test_pinned_pre_tool_timeout_vetoes_tool_and_late_ledger_write(hermes, scope, monkeypatch):
    from gateway.config import PlatformConfig
    from hermes_cli import plugins
    from squire_overlay.adapter import SquireAdapter, _current_event

    adapter = SquireAdapter(PlatformConfig())
    store = adapter.store
    store.accept([event(scope)], scope)
    token = _current_event.set(adapter._message_event(store.claim()))
    release = threading.Event()
    completed = threading.Event()
    started = threading.Event()
    tool_start = Store.tool_start

    def delayed(*args, **kwargs):
        started.set()
        try:
            release.wait(5)
            return tool_start(*args, **kwargs)
        finally:
            completed.set()

    monkeypatch.setattr(Store, "tool_start", delayed)
    monkeypatch.setattr(plugins, "_resolve_hook_callback_timeout", lambda: 0.1)
    try:
        action, message = await asyncio.to_thread(plugins.get_pre_tool_call_directive, "memory", {}, tool_call_id="delayed")
        assert started.is_set() and action == "block" and "timed out" in message
        assert store.finish("one", False, terminal_failure=True) == "failed"
    finally:
        release.set()
        _current_event.reset(token)
    assert await asyncio.to_thread(completed.wait, 5)
    with store.db() as db:
        assert db.execute("SELECT COUNT(*) FROM tools").fetchone()[0] == 0
