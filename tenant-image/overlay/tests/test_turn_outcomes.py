import asyncio
import json
import pytest

from test_runtime import event


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome",["handler error","provider error","still running","dispatch rejected","dispatch raised"])
async def test_pinned_gateway_turn_outcome_controls_fifo(hermes,scope,monkeypatch,caplog,outcome):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter

    adapter=SquireAdapter(PlatformConfig())
    seen=[]
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    if outcome.startswith("dispatch "):
        dispatch=adapter.handle_message
        async def fail_dispatch(message):
            if message.message_id=="two":
                await dispatch(message)
            elif outcome=="dispatch raised":
                raise RuntimeError("private error detail")
        monkeypatch.setattr(adapter,"handle_message",fail_dispatch)

    async def handler(message):
        seen.append(message.message_id)
        if message.message_id=="two":
            return "Follow-up"
        if outcome=="handler error":
            raise ValueError("private error detail")
        message._heartbeat_execution_started=True
        adapter.record_worker_outcome(message.message_id,"running")
        if outcome=="provider error":
            adapter.record_worker_outcome(message.message_id,"failed")
            return "Existing safe error reply"
        adapter.record_worker_outcome(message.message_id,"abandoned")
        return "Existing timeout reply"

    adapter.set_message_handler(handler)
    adapter.store.accept([event(scope),event(scope,"two")],scope)
    await adapter.connect()
    try:
        async with asyncio.timeout(5):
            while True:
                with adapter.store.db() as db:
                    rows=db.execute("SELECT state,failure FROM inbox ORDER BY sequence").fetchall()
                if rows[0]["state"]=="uncertain" or rows[1]["state"]=="done":
                    break
                await asyncio.sleep(.025)
        with adapter.store.db() as db:
            outgoing=[json.loads(row[0])["text"] for row in db.execute("SELECT payload FROM outbox")]
        if outcome in {"still running","dispatch raised"}:
            reason="gateway_executor_abandoned" if outcome=="still running" else "gateway_dispatch_failed"
            assert [(row["state"],row["failure"]) for row in rows]==[
                ("uncertain",reason),("pending",None)]
            assert seen==(["one"] if outcome=="still running" else [])
            assert "Follow-up" not in outgoing
        else:
            reason="gateway_dispatch_failed" if outcome=="dispatch rejected" else "gateway_handler_failed"
            assert [(row["state"],row["failure"]) for row in rows]==[
                ("failed",reason),("done",None)]
            assert seen==(["two"] if outcome=="dispatch rejected" else ["one","two"])
            assert len(outgoing)==2
            expected="Existing safe error reply" if outcome=="provider error" else "couldn’t complete"
            assert any(expected in content for content in outgoing)
            assert all("private error detail" not in content for content in outgoing)
        assert all("private error detail" not in record.getMessage() for record in caplog.records)
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("queue_state",["ready","uncertain","earlier hook lost"])
async def test_native_drain_uses_the_queued_events_durable_identity(hermes,scope,monkeypatch,queue_state):
    from gateway.config import PlatformConfig
    from hermes_cli.plugins import get_pre_tool_call_directive,invoke_hook
    from squire_overlay.adapter import SquireAdapter,_current_event

    adapter=SquireAdapter(PlatformConfig())
    adapter._busy_text_debounce_seconds=0
    adapter.store.accept([event(scope),event(scope,"two")],scope)
    first=adapter._message_event(adapter.store.claim())
    started,release=asyncio.Event(),asyncio.Event()
    seen=[]

    def run_two_hooks():
        for call in ("first-tool","second-tool"):
            directive,_=get_pre_tool_call_directive("memory",{},tool_call_id=call)
            assert directive is None
            invoke_hook("post_tool_call",tool_name="memory",args={},tool_call_id=call)

    async def handler(message):
        seen.append(message.message_id)
        if message.message_id=="one":
            started.set()
            await release.wait()
            return "First response"
        await asyncio.to_thread(run_two_hooks)
        return "Second response"

    adapter.set_message_handler(handler)
    if queue_state=="earlier hook lost":
        complete=adapter.on_processing_complete
        async def skip_first_completion(message,outcome):
            if message.message_id!="one":
                await complete(message,outcome)
        monkeypatch.setattr(adapter,"on_processing_complete",skip_first_completion)
    # Match the rc18 scheduling gap: the durable driver claimed B while A
    # still owned Hermes' session guard, so Hermes accepted B in its queue.
    old_context=_current_event.set(first)
    try:
        await adapter.handle_message(first)
        async with asyncio.timeout(5):
            await started.wait()
            second=adapter._message_event(adapter.store.claim_control(lambda pending: pending["event_id"]=="two"))
            await adapter.handle_message(second)
            assert second._gateway_accepted
            assert adapter._pending_messages[adapter._event_session_key(first)] is second
            if queue_state=="uncertain":
                adapter.store.finish("two",False,reason="gateway_completion_missing")
            release.set()
            while adapter._background_tasks or adapter._active_sessions:
                await asyncio.sleep(.025)
        assert _current_event.get() is first
    finally:
        release.set()
        _current_event.reset(old_context)

    with adapter.store.db() as db:
        completed=[(r["event_id"],r["state"]) for r in db.execute("SELECT event_id,state FROM inbox ORDER BY sequence")]
        tools=[(r["event_id"],r["state"]) for r in db.execute("SELECT event_id,state FROM tools ORDER BY operation_id")]
        replies={item["text"]:(item.get("cause_event_id"),item.get("reply_to"))
                 for item in (json.loads(r[0]) for r in db.execute("SELECT payload FROM outbox"))}
    if queue_state!="ready":
        assert seen==["one"]
        expected=[("one","done"),("two","uncertain")] if queue_state=="uncertain" else [
            ("one","uncertain"),("two","pending")]
        assert completed==expected
        assert tools==[]
        assert replies=={"First response":("one","provider-one")}
    else:
        assert seen==["one","two"]
        assert completed==[("one","done"),("two","done")]
        assert tools==[("two","done"),("two","done")]
        assert replies=={"First response":("one","provider-one"),"Second response":("two","provider-two")}
