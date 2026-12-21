import asyncio
import json
import time
import types
import pytest


@pytest.mark.asyncio
async def test_agent_set_goal_is_judged_by_the_gateway_post_turn_hook(hermes,scope,monkeypatch):
    import model_tools
    from hermes_cli import goals
    from gateway.run_goals import GatewayGoalsMixin
    # The agent loop passes session_id=agent.session_id (agent/tool_executor.py); the gateway built
    # that agent with session_entry.session_id, the same id the post-turn hook resolves.
    result=json.loads(model_tools.handle_function_call("squire_set_goal",{"goal":"Ship the landing page"},session_id="sess-1"))
    assert result["status"]=="set" and result["max_turns"]==20
    judged=[];queued=[]
    def judge(goal,last_response,**kwargs):
        judged.append((goal,last_response,kwargs.get("active_delegations")))
        return "continue","not finished",False,None,False
    monkeypatch.setattr(goals,"judge_goal",judge)
    class Runner(GatewayGoalsMixin):
        config={}
        class async_session_store:
            @staticmethod
            async def get_or_create_session(source,touch_activity=True):return types.SimpleNamespace(session_id="sess-1")
        async def _run_in_executor_with_context(self,func,*args):return func(*args)
        async def _defer_goal_status_notice_after_delivery(self,source,message):pass
        def _delivery_adapter_for(self,source):return object()
        def _session_key_for_source(self,source):return "agent:main:squire:dm:conversation-a"
        def _enqueue_fifo(self,key,event,adapter):queued.append(event)
    source=types.SimpleNamespace(message_id=None)
    # Internal turns (a background result arriving) are judged too.
    await Runner()._run_post_turn_hooks(agent_result={"final_response":"Built the hero section."},source=source,is_internal=True)
    assert judged==[("Ship the landing page","Built the hero section.",0)]
    assert len(queued)==1 and queued[0].text.startswith("[Continuing toward your standing goal") and not queued[0].internal
    assert json.loads(model_tools.handle_function_call("squire_set_goal",{"goal":""},session_id="sess-1"))=={"status":"cleared"}
    await Runner()._run_post_turn_hooks(agent_result={"final_response":"Done."},source=source,is_internal=False)
    assert len(judged)==1 and len(queued)==1


def test_goal_tool_is_private_runtime_only(hermes,scope,monkeypatch):
    from tools.registry import registry
    assert registry.get_entry("squire_set_goal") is not None
    monkeypatch.setenv("SQUIRE_RUNTIME_KIND","group")
    from hermes_cli.plugins import _reset_plugin_managers_for_tests,discover_plugins,get_plugin_manager
    _reset_plugin_managers_for_tests();discover_plugins(force=True)
    plugin=get_plugin_manager()._plugins["squire-overlay"]
    assert "squire_set_goal" not in plugin.tools_registered and "transform_tool_result" not in plugin.hooks_registered


@pytest.mark.parametrize("model,expected",[
    ({"provider":"openai-codex","default":"gpt-5.4"},("openai-codex","gpt-5.4")),
    ({"provider":"anthropic","default":"claude-sonnet-5"},("anthropic","claude-sonnet-5")),
])
def test_goal_judge_defaults_to_the_tenants_main_route(scope,monkeypatch,model,expected):
    import yaml
    from agent import auxiliary_client
    (scope.home/"config.yaml").write_text(yaml.safe_dump({"model":model}))
    # The upstream default (provider auto, empty model) is the "main route"; nothing to configure.
    assert auxiliary_client._resolve_task_provider_model("goal_judge")[:2]==("auto",None)
    seen=[]
    monkeypatch.setattr(auxiliary_client,"resolve_provider_client",lambda provider,model,**kwargs:(seen.append((provider,model)),(object(),model))[1])
    auxiliary_client._resolve_auto_route(task="goal_judge")
    assert seen==[expected]


@pytest.mark.asyncio
async def test_internal_notices_keep_the_agent_talking_and_working(hermes,scope,monkeypatch):
    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from tools.process_registry_notifications import _format_async_delegation
    from squire_overlay.adapter import SquireAdapter,_NOTICE_REWRITES
    batch=_format_async_delegation({"delegation_id":"d1","is_batch":True,"group":"a","goals":["one","two"],"results":[{"task_index":0,"status":"completed","summary":"ok"}]})
    processes=GatewayRunner._format_coalesced_process_completions([("x",{"session_id":"p1","exit_code":0},None),("y",{"session_id":"p2","exit_code":0},None)])
    (absorb,report),(siblings,keep_going)=_NOTICE_REWRITES
    assert absorb in processes and siblings in batch  # upstream wording this override depends on
    seen=[]
    async def capture(self,event):seen.append(event.text)
    monkeypatch.setattr(BasePlatformAdapter,"handle_message",capture)
    adapter=SquireAdapter(PlatformConfig())
    source=adapter.build_source(chat_id=scope.conversation_id,chat_type="dm")
    for text in (processes,batch):await adapter.handle_message(MessageEvent(text=text,source=source,internal=True))
    await adapter.handle_message(MessageEvent(text=absorb,source=source))
    assert absorb not in seen[0] and report in seen[0]
    assert siblings not in seen[1] and keep_going in seen[1]
    assert seen[2]==absorb  # an owner's own message is never rewritten


@pytest.mark.asyncio
@pytest.mark.parametrize("command,resumes",[("/goal status",True),("/goal pause",False)])
async def test_owner_message_goes_before_a_goal_continuation(hermes,scope,monkeypatch,command,resumes):
    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.platforms.event import MessageEvent
    from hermes_cli.goals import GoalManager
    from squire_overlay.adapter import SquireAdapter
    from test_runtime import event
    spawned=[];seen=[]
    monkeypatch.setattr(BasePlatformAdapter,"_spawn_drain_task",lambda self,pending,key:spawned.append(pending.text))
    adapter=SquireAdapter(PlatformConfig())
    adapter.gateway_runner=types.SimpleNamespace(session_store=types.SimpleNamespace(peek_session_id=lambda key:"sess-1"))
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    GoalManager("sess-1").set("Ship it")
    async def handler(message):
        # A command answers without an agent turn, so no judge re-queues the continuation.
        seen.append(message.text)
        if message.text=="/goal pause":GoalManager("sess-1").pause()
        return "ok"
    adapter.set_message_handler(handler)
    source=adapter.build_source(chat_id=scope.conversation_id,chat_type="dm")
    continuation=MessageEvent(text="[Continuing toward your standing goal]\nGoal: Ship it",source=source)
    background=MessageEvent(text="[ASYNC DELEGATION COMPLETE — d1]",source=source,internal=True)
    check_in=event(scope);check_in["payload"]["text"]=command
    adapter.store.accept([check_in],scope)
    adapter._spawn_drain_task(continuation,"k");adapter._spawn_drain_task(background,"k")
    assert spawned==[background.text]  # a background result is never held back
    await adapter.connect()
    try:
        for _ in range(60):
            if seen and (spawned[1:] or not resumes):await asyncio.sleep(.3);break
            await asyncio.sleep(.05)
    finally:await adapter.disconnect()
    assert seen==[command]
    assert spawned==[background.text]+([continuation.text] if resumes else [])
    assert adapter._parked_goal is None


@pytest.mark.asyncio
async def test_silence_nudge(hermes,scope,monkeypatch):
    import model_tools
    from gateway.config import PlatformConfig
    from squire_overlay import adapter as module,persistence
    now=[1000.0];monkeypatch.setattr(time,"monotonic",lambda:now[0])
    live=module.SquireAdapter(PlatformConfig())
    live.gateway_runner=types.SimpleNamespace(_running_agents={"agent:main:squire:dm:conversation-a":types.SimpleNamespace(session_id="parent")})
    monkeypatch.setattr(module,"_live",live);monkeypatch.setitem(persistence._turn,"id",None)
    def tool(session_id="parent",turn_id="t1"):
        # The real hook dispatch every tool result goes through.
        return model_tools._apply_transform_tool_result_hook("terminal",{},"output",5,model_tools._CallIds("task",session_id,"call",turn_id))
    now[0]+=3600
    assert tool()=="output"  # an hour since the last reply, but the clock starts no earlier than the turn
    now[0]+=299;assert tool()=="output"
    now[0]+=2;assert tool()=="output"+persistence.NUDGE
    assert tool()=="output"  # not again straight away
    now[0]+=301
    assert tool(session_id="delegate")=="output"  # background agents are never nudged
    assert tool().endswith(persistence.NUDGE)
    now[0]+=301;assert tool()=="output"  # at most two per turn
    assert tool(turn_id="t2")=="output"
    now[0]+=200
    persistence.heard(session_id="parent")  # the agent's own interim message
    now[0]+=200;assert tool(turn_id="t2")=="output"
    await live.send(scope.conversation_id,"⏳ Working — 5 min",metadata={"_interim_send":True})
    now[0]+=101;assert tool(turn_id="t2").endswith(persistence.NUDGE)
    now[0]+=301
    await live.send(scope.conversation_id,"Here is the result")
    assert tool(turn_id="t2")=="output"


@pytest.mark.asyncio
async def test_interim_commentary_reaches_the_squire_outbox(hermes,scope):
    from hermes_cli.config import load_config
    from gateway.config import PlatformConfig
    from gateway.display_config import resolve_display_setting
    from gateway.stream_consumer import GatewayStreamConsumer
    from squire_overlay.adapter import SquireAdapter
    config=load_config()
    assert resolve_display_setting(config,"squire","interim_assistant_messages",True) is True
    assert resolve_display_setting(config,"squire","tool_progress") in {"off",False}
    adapter=SquireAdapter(PlatformConfig())
    consumer=GatewayStreamConsumer(adapter=adapter,chat_id=scope.conversation_id)
    consumer.stream_deltas_enabled=False
    task=asyncio.create_task(consumer.run())
    consumer.on_commentary("Checking the repository first.");consumer.finish()
    await asyncio.wait_for(task,5)
    assert json.loads(adapter.store.outbox()["payload"])["text"]=="Checking the repository first."


@pytest.mark.asyncio
async def test_owner_controls_reach_a_goal_turn_while_other_messages_wait(hermes,scope,monkeypatch):
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter
    from test_runtime import event
    adapter=SquireAdapter(PlatformConfig());seen=[]
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(adapter.broker,"request",lambda *args,**kwargs:{"approvals":[]})
    async def handler(message):seen.append(message.text)
    adapter.set_message_handler(handler)
    # A goal continuation (not a durable turn) owns the session, e.g. waiting on /approve.
    key="agent:main:squire:dm:conversation-a";running=asyncio.get_running_loop().create_future()
    adapter._active_sessions[key]=asyncio.Event();adapter._session_tasks[key]=running
    question=event(scope,"question");approve=event(scope,"approve");approve["payload"]["text"]="/approve"
    adapter.store.accept([question,approve],scope)
    await adapter.connect()
    try:
        for _ in range(60):
            if seen:break
            await asyncio.sleep(.05)
        assert seen==["/approve"]
        with adapter.store.db() as db:assert db.execute("SELECT state FROM inbox WHERE event_id='question'").fetchone()[0]=="pending"
    finally:
        running.cancel();await adapter.disconnect()
