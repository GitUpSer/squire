import asyncio
import json
import os
import sqlite3
import time
from dataclasses import replace
from io import BytesIO
import pytest
from squire_overlay.store import Store,ScopeError,QueueFull


def event(scope,identifier="one"):
    return {"event_id":identifier,"conversation_id":scope.conversation_id,"tenant_id":scope.tenant_id,"runtime_id":scope.runtime_id,"chat_type":scope.kind,"sender_id":"sender-hash","provider_message_id":"provider-"+identifier,"timestamp":12345.0,"payload":{"text":"Hello","expires_at":None}}


def test_idle_poll_does_not_compete_for_write_lock(scope, monkeypatch):
    store = Store(scope.database)
    connect = sqlite3.connect
    with store.db() as writer:
        writer.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(sqlite3, "connect", lambda path, timeout: connect(path, timeout=0))
        assert store.claim() is None


def test_commit_dedup_scope_and_conflict(scope):
    store=Store(scope.database);payload=event(scope)
    assert store.accept([payload],scope)==["one"]
    assert Store(scope.database).accept([payload],scope)==["one"]
    conflicting={**payload,"payload":{"text":"different","expires_at":None}}
    with pytest.raises(ScopeError):store.accept([conflicting],scope)
    with pytest.raises(ScopeError):store.accept([{**payload,"conversation_id":"other"}],scope)
    assert store.claim()==payload
    assert store.claim() is None


def test_restart_never_reexecutes_uncertain_tool(scope,caplog):
    store=Store(scope.database);store.accept([event(scope),event(scope,"two")],scope)
    store.claim();assert store.tool_start("terminal",{"command":"external action"},"call1",event_id="one")
    restarted=Store(scope.database)
    with caplog.at_level("INFO",logger="squire_overlay.store"):
        assert restarted.recover()==["one"]
        assert restarted.claim() is None
        assert restarted.claim() is None
    assert "pending=1 running=1 uncertain=0" in caplog.text
    assert caplog.text.count("kind=blocked count=1")==1
    assert "external action" not in caplog.text and "Hello" not in caplog.text
    assert restarted.resolve("one")
    assert restarted.claim()["event_id"]=="two"


def test_batch_rollback_on_one_invalid_scope(scope):
    store=Store(scope.database)
    with pytest.raises(ScopeError):store.accept([event(scope),{**event(scope,"two"),"tenant_id":"different"}],scope)
    assert store.claim() is None


@pytest.mark.parametrize("deadline",["missing",True,1.5,"1000",0,-1,253402300800])
def test_expiry_contract_rejected_before_persisting_batch(scope,deadline):
    store=Store(scope.database);bad=event(scope,"invalid")
    if deadline=="missing":bad["payload"].pop("expires_at")
    else:bad["payload"]["expires_at"]=deadline
    with pytest.raises(ScopeError):store.accept([event(scope),bad],scope)
    with store.db() as db:assert db.execute("SELECT count(*) FROM inbox").fetchone()[0]==0


def test_queued_reply_expiry_survives_restart_and_prevents_broker_call(scope,monkeypatch):
    from squire_overlay.client import Broker
    clock=[1000];monkeypatch.setattr("squire_overlay.store.time.time",lambda:clock[0])
    store=Store(scope.database)
    store.enqueue({"response_key":"reply","conversation_id":scope.conversation_id,"text":"private reply","_expires_at":1001})
    clock[0]=1001;broker=Broker(scope)
    monkeypatch.setattr(broker,"request",lambda *args,**kwargs:pytest.fail("expired reply reached broker"))
    assert broker.flush(Store(scope.database))
    with store.db() as db:assert db.execute("SELECT state FROM outbox").fetchone()[0]=="cancelled"


@pytest.mark.parametrize("parent_expiry,scheduled,allowed",[(None,False,True),(999,False,False),("missing",False,False),("absent",False,False),("absent",True,True)])
def test_legacy_outbox_requires_known_parent_deadline_or_scheduled_origin(scope,monkeypatch,parent_expiry,scheduled,allowed):
    from squire_overlay.client import Broker
    monkeypatch.setattr("squire_overlay.store.time.time",lambda:1000)
    store=Store(scope.database)
    if parent_expiry!="absent":
        incoming=event(scope);incoming["payload"]["expires_at"]=parent_expiry if parent_expiry!="missing" else None
        store.accept([incoming],scope)
        if parent_expiry=="missing":
            incoming["payload"].pop("expires_at")
            with store.db() as db:db.execute("UPDATE inbox SET payload=?",(json.dumps(incoming),))
    payload={"response_key":"legacy","text":"reply","priority":"scheduled" if scheduled else "interactive"}
    if not scheduled:payload["cause_event_id"]="one"
    store.enqueue(payload);broker=Broker(scope);sent=[]
    monkeypatch.setattr(broker,"request",lambda *args,**kwargs:sent.append(args[2]) or {"operation_id":"accepted"})
    broker.flush(Store(scope.database))
    assert bool(sent)==allowed


def test_unexpired_reply_does_not_send_internal_expiry_field(scope,monkeypatch):
    from squire_overlay.client import Broker
    monkeypatch.setattr("squire_overlay.store.time.time",lambda:1000)
    store=Store(scope.database);store.enqueue({"response_key":"reply","text":"reply","_expires_at":1001})
    broker=Broker(scope);sent=[]
    monkeypatch.setattr(broker,"request",lambda *args,**kwargs:sent.append(args[2]) or {"operation_id":"accepted"})
    assert broker.flush(store)
    assert sent==[{"response_key":"reply","text":"reply"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_before_processing",[True,False])
async def test_actual_adapter_expiry_before_turn_and_during_generation(hermes,scope,monkeypatch,expires_before_processing):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter
    clock=[1000];monkeypatch.setattr("squire_overlay.store.time.time",lambda:clock[0])
    adapter=SquireAdapter(PlatformConfig());seen=[]
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    async def handler(message):
        seen.append(message.text);clock[0]=1001
        return "Do not send after expiry"
    adapter.set_message_handler(handler)
    incoming=event(scope);incoming["payload"]["expires_at"]=1000 if expires_before_processing else 1001
    adapter.store.accept([incoming],scope)
    await adapter.connect()
    try:
        for _ in range(80):
            with adapter.store.db() as db:state=db.execute("SELECT state FROM inbox").fetchone()[0]
            if state not in {"pending","running"}:break
            await asyncio.sleep(.025)
        assert seen==([] if expires_before_processing else ["Hello"])
        assert adapter.store.outbox() is None
        if expires_before_processing:assert state=="cancelled"
    finally:await adapter.disconnect()


def test_durable_outbound_keys_cannot_change_content(scope):
    store=Store(scope.database)
    payload={"response_key":"response","conversation_id":scope.conversation_id,"text":"hello"}
    store.enqueue(payload);store.enqueue(payload)
    with pytest.raises(ScopeError):store.enqueue({**payload,"text":"wrong"})
    assert Store(scope.database).outbox()["response_key"]=="response"


def test_http_ack_requires_scope_and_persisted_batch(scope):
    from squire_overlay.http import handle
    class Handler:
        headers={"Authorization":"Bearer "+scope.ingress_token}
        close_connection=False
        def _respond(self,status,payload):self.result=(status,payload)
    handler=Handler();body=json.dumps({"events":[event(scope)]}).encode();handler.headers["Content-Length"]=str(len(body));handler.rfile=BytesIO(body)
    assert handle(handler,"/events")
    assert handler.result[0]==202 and handler.result[1]["accepted"]
    assert Store(scope.database).claim()["event_id"]=="one"
    handler.headers["Authorization"]="Bearer "+scope.egress_token
    handle(handler,"/events");assert handler.result[0]==401


def test_real_plugin_registration_and_named_session(hermes,scope):
    plugin=hermes._plugins.get("squire-overlay")
    assert plugin and plugin.enabled and plugin.error is None, getattr(plugin,"error",None)
    from gateway.platform_registry import platform_registry
    from gateway.config import Platform,PlatformConfig
    from gateway.session import SessionSource,build_session_key
    assert platform_registry.is_registered("squire")
    source=SessionSource(platform=Platform("squire"),chat_id=scope.conversation_id,chat_type="dm")
    assert build_session_key(source)=="agent:main:squire:dm:conversation-a"
    source.chat_type="group";source.user_id="member-one"
    assert build_session_key(source,group_sessions_per_user=False)=="agent:main:squire:group:conversation-a"
    assert {"pre_tool_call","post_tool_call"}<=set(plugin.hooks_registered)


@pytest.mark.parametrize("kind",["dm","group"])
def test_prepared_runtime_loads_with_real_gateway_config(hermes,scope,monkeypatch,kind):
    import yaml
    from squire_overlay.bootstrap import prepare
    from gateway.config import GatewayConfig,Platform,load_gateway_config
    monkeypatch.setenv("SQUIRE_RUNTIME_KIND",kind)
    prepare()
    raw=yaml.safe_load((scope.home/"config.yaml").read_text())
    # Exercise both the typed parser and the actual startup YAML/env loader.
    # Plugin discovery alone does not parse HomeChannel's required platform.
    for config in (GatewayConfig.from_dict(raw),load_gateway_config()):
        platform=config.platforms[Platform("squire")]
        assert platform.enabled
        assert platform.home_channel.platform==Platform("squire")
        assert platform.home_channel.chat_id==scope.conversation_id
        assert not platform.gateway_restart_notification
        assert not platform.typing_indicator
        assert not any(value.enabled for key,value in config.platforms.items() if key!=Platform("squire"))


def test_real_group_tools_block_private_access(hermes,scope,monkeypatch):
    monkeypatch.setenv("SQUIRE_RUNTIME_KIND","group")
    from hermes_cli.plugins import _reset_plugin_managers_for_tests,discover_plugins,get_pre_tool_call_directive
    _reset_plugin_managers_for_tests();discover_plugins(force=True)
    for tool in ("terminal","browser","read_file","send_message","delegate_task","execute_code"):
        action,message=get_pre_tool_call_directive(tool,{})
        assert action=="block",tool
    from squire_overlay.adapter import SquireAdapter
    from gateway.config import PlatformConfig
    assert SquireAdapter(PlatformConfig()).toolsets_for_source(None)==["memory","squire-group"]


def test_background_agents_keep_tools_after_parent_turn_ends(hermes,scope):
    import contextvars,threading,types
    from hermes_cli.plugins import get_pre_tool_call_directive
    from squire_overlay.adapter import _current_event
    store=Store(scope.database);store.accept([event(scope)],scope);store.claim()
    owner={"session_id":"parent","turn_id":"parent-turn"}
    token=_current_event.set(types.SimpleNamespace(metadata={"squire_event_id":"one"}))
    try:
        assert get_pre_tool_call_directive("memory",{},tool_call_id="first",**owner)==(None,None)
        store.finish("one",True)
        # A delegate/cron child runs in a copy of the parent's context on another thread.
        child=[];context=contextvars.copy_context()
        thread=threading.Thread(target=lambda:child.append(context.run(get_pre_tool_call_directive,"memory",{},
            tool_call_id="child",session_id="child",turn_id="child-turn")))
        thread.start();thread.join()
        assert child==[(None,None)]
        assert get_pre_tool_call_directive("memory",{},tool_call_id="second",**owner)[0]=="block"
        # Mid-turn compaction rotates session_id; the owner turn must stay fenced.
        assert get_pre_tool_call_directive("memory",{},tool_call_id="rotated",session_id="rotated",turn_id="parent-turn")[0]=="block"
        # Without hook identity the ledger stays strict.
        assert get_pre_tool_call_directive("memory",{},tool_call_id="third")[0]=="block"
    finally:_current_event.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_context",[None,"The second option is blue","broker unavailable"])
async def test_real_adapter_processing_completion_and_scoped_outbox(hermes,scope,monkeypatch,reply_context):
    from squire_overlay.adapter import SquireAdapter
    from squire_overlay.client import BrokerError
    from gateway.config import PlatformConfig
    from gateway.run_inbound import GatewayInboundMixin
    adapter=SquireAdapter(PlatformConfig(extra={"group_sessions_per_user":False}))
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    def request(method,path,**kwargs):
        if path=="/v1/reply-context/one":
            if reply_context=="broker unavailable":raise BrokerError(503)
            return {"text":reply_context}
        assert path=="/v1/approvals"
        return {"approvals":[]}
    monkeypatch.setattr(adapter.broker,"request",request)
    seen=[]
    async def handler(message):
        prompt=GatewayInboundMixin._prepend_inbound_reply_context(message,message.source,message.text)
        seen.append((message.reply_to_message_id,prompt))
        return "A real adapter reply"
    adapter.set_message_handler(handler)
    incoming=event(scope);incoming["payload"]["reply_to"]="agent-answer"
    adapter.store.accept([incoming],scope)
    await adapter.connect()
    for _ in range(100):
        with adapter.store.db() as db:state=db.execute("SELECT state FROM inbox").fetchone()[0]
        if state=="done":break
        await asyncio.sleep(.05)
    await adapter.disconnect()
    assert state=="done"
    expected_text=None if reply_context=="broker unavailable" else reply_context
    expected_prompt=f'[Replying to your previous message: "{expected_text}"]\n\nHello' if expected_text else "Hello"
    assert seen==[("agent-answer",expected_prompt)]
    payload=json.loads(adapter.store.outbox()["payload"])
    assert payload["conversation_id"]==scope.conversation_id
    assert payload["cause_event_id"]=="one"
    assert payload["text"]=="A real adapter reply"
    result=await adapter.send("another-conversation","wrong recipient")
    assert not result.success


@pytest.mark.asyncio
async def test_owner_approval_can_resolve_while_turn_waits(hermes,scope,monkeypatch):
    from squire_overlay.adapter import SquireAdapter
    from gateway.config import PlatformConfig
    adapter=SquireAdapter(PlatformConfig());approved=asyncio.Event();seen=[]
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    async def handler(message):
        seen.append(message.text)
        if message.text=="/approve":approved.set();return "Approved"
        await asyncio.wait_for(approved.wait(),3)
        return "Action completed"
    adapter.set_message_handler(handler)
    adapter.store.accept([event(scope)],scope)
    await adapter.connect()
    try:
        for _ in range(40):
            if seen:break
            await asyncio.sleep(.05)
        approval=event(scope,"approval-command");approval["payload"]["text"]="/approve"
        adapter.store.accept([approval],scope)
        for _ in range(100):
            with adapter.store.db() as db:states=[row[0] for row in db.execute("SELECT state FROM inbox ORDER BY sequence")]
            if states==["done","done"]:break
            await asyncio.sleep(.05)
        assert states==["done","done"]
        assert seen==["Hello","/approve"]
    finally:await adapter.disconnect()


@pytest.mark.asyncio
async def test_revoked_queued_approval_never_reaches_model(hermes,scope,monkeypatch):
    from squire_overlay.adapter import SquireAdapter
    from gateway.config import PlatformConfig
    adapter=SquireAdapter(PlatformConfig());seen=[]
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    async def handler(message):seen.append(message);return "Must not run"
    adapter.set_message_handler(handler)
    adapter.store.accept([event(scope,"approval:revoked")],scope)
    await adapter.connect()
    try:
        for _ in range(40):
            with adapter.store.db() as db:state=db.execute("SELECT state FROM inbox").fetchone()[0]
            if state=="cancelled":break
            await asyncio.sleep(.05)
        assert state=="cancelled" and not seen
    finally:await adapter.disconnect()


@pytest.mark.parametrize("timestamp",[None,"tomorrow",float("nan"),float("inf"),True,-1,253402300800])
def test_malformed_timestamp_cannot_poison_ordered_runtime(scope,timestamp):
    payload=event(scope);payload["timestamp"]=timestamp
    with pytest.raises(ScopeError):Store(scope.database).accept([payload],scope)
    assert Store(scope.database).claim() is None


@pytest.mark.parametrize("original_notice",["expired","accepted"])
def test_new_arrivals_get_durable_notice_during_existing_pause(scope,monkeypatch,original_notice):
    monkeypatch.setattr("squire_overlay.store.time.time",lambda:1000)
    store=Store(scope.database)
    original=event(scope)
    if original_notice=="expired":original["payload"]["expires_at"]=999
    store.accept([original],scope)
    store.claim()
    store.finish("one",False)
    if original_notice=="accepted":
        assert store.claim() is None
        assert store.outbox()["response_key"]=="recovery:one"
        store.outbox_result("recovery:one",operation_id="already-accepted")
    store=Store(scope.database)
    store.recover()
    store.accept([event(scope,"two"),event(scope,"three")],scope)
    assert store.claim() is None
    notice=json.loads(store.outbox()["payload"])
    assert notice["response_key"]=="blocked:three"
    assert notice["cause_event_id"]=="three" and notice["_expires_at"] is None
    store.outbox_result(notice["response_key"],operation_id="notice-accepted")
    assert store.claim() is None and store.outbox() is None
    assert store.resolve("one")
    assert store.claim()["event_id"]=="two"


@pytest.mark.asyncio
async def test_missing_completion_hook_notifies_and_keeps_turn_fenced(hermes,scope,monkeypatch):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter
    adapter=SquireAdapter(PlatformConfig())
    seen=[]

    async def handler(message):
        seen.append(message.message_id)

    async def missing_hook(*args):
        pass

    adapter.set_message_handler(handler)
    monkeypatch.setattr(adapter,"on_processing_complete",missing_hook)
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    adapter.store.accept([event(scope),event(scope,"two")],scope)
    await adapter.connect()
    try:
        async with asyncio.timeout(5):
            while not adapter.store.outbox():await asyncio.sleep(.025)
        assert adapter.store.outbox()["response_key"]=="blocked:two"
        assert seen==["one"]
        assert adapter.store.resolve("one")
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_unrelated_completion_does_not_release_active_waiter(hermes,scope):
    from gateway.config import PlatformConfig
    from gateway.platforms.event import MessageEvent,ProcessingOutcome
    from squire_overlay.adapter import SquireAdapter
    adapter=SquireAdapter(PlatformConfig())
    adapter.store.accept([event(scope)],scope)
    adapter.store.claim()
    finished=asyncio.Event()
    adapter._completion=("one",finished)
    source=adapter.build_source(chat_id=scope.conversation_id,chat_type="dm")
    await adapter.on_processing_complete(MessageEvent(text="",source=source,message_id="old"),ProcessingOutcome.SUCCESS)
    assert not finished.is_set()
    await adapter.on_processing_complete(MessageEvent(text="",source=source,message_id="one"),ProcessingOutcome.SUCCESS)
    assert finished.is_set()


@pytest.mark.parametrize("used_tool",[True,False])
def test_cancelled_turn_only_pauses_if_tool_outcome_needs_review(scope,used_tool):
    store=Store(scope.database)
    store.accept([event(scope),event(scope,"two")],scope)
    store.claim()
    if used_tool:assert store.tool_start("example",{},"call",event_id="one")
    store.finish("one",False,cancelled=True)
    next_turn=store.claim()
    if used_tool:
        assert next_turn is None
        assert store.outbox()["response_key"]=="blocked:two"
    else:
        assert next_turn["event_id"]=="two"
        assert store.outbox() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stop",[False,True])
async def test_live_stall_notifies_queued_customer_without_releasing_turn(hermes,scope,monkeypatch,stop):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT","0.05")
    monkeypatch.setattr("squire_overlay.adapter._STALL_NOTICE_GRACE_SECONDS",0)
    adapter=SquireAdapter(PlatformConfig())
    release=asyncio.Event()
    seen=[]

    async def handler(message):
        seen.append(message.message_id)
        if message.message_id=="one":await release.wait()
        return "A reply"

    adapter.set_message_handler(handler)
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    adapter.store.accept([event(scope),event(scope,"two")],scope)
    await adapter.connect()
    try:
        async with asyncio.timeout(5):
            while not adapter.store.outbox():await asyncio.sleep(.025)
        notice=json.loads(adapter.store.outbox()["payload"])
        assert notice["response_key"]=="waiting:two" and notice["cause_event_id"]=="two"
        assert not adapter.store.resolve("one") and seen==["one"]
        if stop:
            command=event(scope,"stop")
            command["payload"]["text"]="/stop"
            adapter.store.accept([command],scope)
        else:release.set()
        expected_states=["cancelled","done","done"] if stop else ["done","done"]
        async with asyncio.timeout(5):
            while True:
                with adapter.store.db() as db:
                    states=[row[0] for row in db.execute("SELECT state FROM inbox ORDER BY sequence")]
                if states==expected_states:break
                await asyncio.sleep(.025)
        assert seen==(["one","stop","two"] if stop else ["one","two"])
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_next_turn_waits_for_successful_session_cleanup(hermes,scope,monkeypatch):
    from gateway.config import PlatformConfig
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.plugins import get_pre_tool_call_directive
    from squire_overlay.adapter import SquireAdapter
    adapter=SquireAdapter(PlatformConfig())
    cleaning=asyncio.Event()
    release=asyncio.Event()
    seen=[]

    async def handler(message):
        seen.append(message.message_id)
        if message.message_id=="two":
            for call_id in ("first","second"):
                directive,_=await asyncio.to_thread(get_pre_tool_call_directive,"memory",{},tool_call_id=call_id)
                assert directive is None
                await asyncio.to_thread(invoke_hook,"post_tool_call",tool_name="memory",args={},tool_call_id=call_id)
        return "Reply for "+message.message_id

    async def cleanup(*args):
        cleaning.set()
        await release.wait()

    adapter.set_message_handler(handler)
    monkeypatch.setattr(adapter,"_fire_post_delivery_callback",cleanup)
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    first=event(scope)
    deadline=int(time.time())+60
    first["payload"]["expires_at"]=deadline
    adapter.store.accept([first],scope)
    await adapter.connect()
    try:
        await asyncio.wait_for(cleaning.wait(),5)
        adapter.store.accept([event(scope,"two")],scope)
        await asyncio.sleep(.3)
        with adapter.store.db() as db:
            assert [row[0] for row in db.execute("SELECT state FROM inbox ORDER BY sequence")]==["done","pending"]
        assert seen==["one"]
        release.set()
        async with asyncio.timeout(5):
            while True:
                with adapter.store.db() as db:
                    states=[row[0] for row in db.execute("SELECT state FROM inbox ORDER BY sequence")]
                if states==["done","done"]:break
                await asyncio.sleep(.025)
        assert seen==["one","two"]
        with adapter.store.db() as db:
            replies=[json.loads(row[0]) for row in db.execute("SELECT payload FROM outbox ORDER BY created")]
            tools=[tuple(row) for row in db.execute("SELECT event_id,state FROM tools ORDER BY started")]
        assert [(row["response_key"],row["cause_event_id"],row["_expires_at"]) for row in replies]==[
            ("event:one:0","one",deadline),("event:two:0","two",None),
        ]
        assert tools==[("two","done"),("two","done")]
        assert Store(scope.database).recover()==[] and Store(scope.database).claim() is None
    finally:
        release.set()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_invalid_legacy_event_does_not_stop_inbox_lane(hermes,scope,monkeypatch):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter
    adapter=SquireAdapter(PlatformConfig())
    seen=[]

    async def handler(message):
        seen.append(message.message_id)
        return "A reply"

    adapter.set_message_handler(handler)
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    original=event(scope)
    adapter.store.accept([original,event(scope,"two")],scope)
    with adapter.store.db() as db:
        db.execute("UPDATE inbox SET payload=? WHERE event_id='one'",(json.dumps({**original,"timestamp":"invalid"}),))
    await adapter.connect()
    try:
        async with asyncio.timeout(5):
            while not adapter.store.outbox():await asyncio.sleep(.025)
        assert seen==["two"]
        assert adapter.store.outbox()["response_key"]=="event:two:0"
    finally:
        await adapter.disconnect()
