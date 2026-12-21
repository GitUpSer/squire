"""Execute behavior extracted from real pinned source, without Hermes' ML stack.

Pass pristine upstream source (copies files and applies real patches), or pass
--applied inside the image. Test source is never reconstructed from patch context.
"""
from __future__ import annotations
import argparse
import ast
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import types
from contextlib import suppress
from unittest.mock import AsyncMock, patch

PATCHES=Path(__file__).resolve().parent
FILES=("gateway/run.py","gateway/run_turn.py","gateway/run_shutdown.py",
       "plugins/platforms/telegram/adapter.py","agent/anthropic_adapter.py","utils.py",
       "cron/scheduler_delivery.py","hermes_cli/container_boot.py","gateway/platforms/base.py",
       "agent/context_compressor.py")


def tree(root,file):return ast.parse((root/file).read_text())


def function(root,file,name,namespace):
    node=next(n for n in ast.walk(tree(root,file)) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name==name)
    module=ast.Module(body=[ast.ImportFrom(module="__future__",names=[ast.alias(name="annotations")],level=0),node],type_ignores=[])
    exec(compile(ast.fix_missing_locations(module),str(root/file),"exec"),namespace)
    return namespace[name]


def status_gate(root):
    fn=function(root,"gateway/run.py","_prepare_gateway_status_message",{
        "os":os,"_gateway_surface_passes_raw_text":lambda p:p=="local",
        "_redact_gateway_user_facing_secrets":lambda t:t,
        "_TELEGRAM_NOISY_STATUS_RE":re.compile(r"^routine compression$"),
        "_gateway_compression_progress_notices_enabled":lambda:False,
        "_COMPRESSION_PROGRESS_STATUS_RE":re.compile(r"^routine compression$"),
        "_looks_like_gateway_provider_error":lambda t:t=="provider error",
        "_gateway_provider_error_reply":lambda t:"A safe provider error"})
    for value in ("","0","off"," OFF "):
        with patch.dict(os.environ,{"SQUIRE_STATUS_NOTICES":value}):
            assert fn("squire","lifecycle","operator detail") is None
            assert fn("squire","warn","provider error")=="A safe provider error"
            assert fn("local","lifecycle","operator detail")=="operator detail"
    with patch.dict(os.environ,{"SQUIRE_STATUS_NOTICES":"all"}):
        assert fn("squire","lifecycle","operator detail")=="operator detail"


def shutdown_gate(root):
    fn=function(root,"gateway/run_shutdown.py","_notify_active_sessions_of_shutdown",{"os":os,"logger":logging.getLogger("test")})
    for value in ("","0"," 0 "):
        with patch.dict(os.environ,{"SQUIRE_SHUTDOWN_NOTICES":value}):
            asyncio.run(fn(object()))
    with patch.dict(os.environ,{"SQUIRE_SHUTDOWN_NOTICES":"all"}):
        try:asyncio.run(fn(object()))
        except AttributeError:pass
        else:raise AssertionError("shutdown opt-in swallowed upstream branch")


def concierge_gate(root):
    class Platform:
        LOCAL="local"
        WEBHOOK="webhook"
        SLACK="slack"
    class P:
        value="squire"
    platform=P();saved=[]
    fn=function(root,"gateway/run_turn.py","_hmwa_first_contact_notes",{
        "os":os,"json":json,"suppress":suppress,"Platform":Platform,"logger":logging.getLogger("test")})
    with tempfile.TemporaryDirectory() as td:
        home=Path(td);(home/".squire").mkdir();state=home/".squire/concierge-state.json"
        cfg=types.SimpleNamespace(platforms={platform:types.SimpleNamespace(home_channel=None)},get_home_channel=lambda _:None)
        source=types.SimpleNamespace(platform=platform,chat_id="opaque-conversation",profile="default")
        runner=types.SimpleNamespace(async_session_store=types.SimpleNamespace(has_any_sessions=AsyncMock(return_value=False)),
            config=cfg,_deliver_platform_notice=AsyncMock())
        mods={"gateway.run":types.SimpleNamespace(_hermes_home=home,_home_target_env_var=lambda _:None,_load_gateway_config=lambda:{}),
            "agent.onboarding":types.SimpleNamespace(PROFILE_BUILD_FLAG="test",is_seen=lambda *a:False,
                mark_seen=lambda *a:None,profile_build_directive=lambda:"competing prompt",profile_build_mode=lambda _:"off"),
            "gateway.config":types.SimpleNamespace(HomeChannel=lambda **kw:types.SimpleNamespace(**kw),persist_home_channel=saved.append)}
        with patch.dict(sys.modules,mods):
            state.write_text(json.dumps({"state":"greet"}))
            notes=[];asyncio.run(fn(runner,source,[],notes))
            assert notes==[] and saved[0].chat_id=="opaque-conversation"
            runner._deliver_platform_notice.assert_not_awaited()
            state.write_text(json.dumps({"state":"complete"}))
            notes=[];asyncio.run(fn(runner,source,[],notes))
            assert len(notes)==1 and "first message" in notes[0]
            state.write_text("invalid json")
            notes=[];asyncio.run(fn(runner,source,[],notes));assert len(notes)==1
            notes=[];asyncio.run(fn(runner,source,[{"role":"user"}],notes));assert notes==[]


def telegram_gate(root):
    source=tree(root,"plugins/platforms/telegram/adapter.py")
    connector=next(n for n in ast.walk(source) if isinstance(n,ast.AsyncFunctionDef) and n.name=="connect")
    guard=next(n for n in ast.walk(connector) if isinstance(n,ast.If)
        and ast.unparse(n.test)=="self._webhook_mode" and "_bot_identity_refresh_loop" in ast.unparse(n))
    for ttl in (-1,0,300):
        calls=[]
        obj=types.SimpleNamespace(_webhook_mode=True,_BOT_IDENTITY_TTL_SECONDS=ttl,name="test",
            _restart_task_attr=lambda *args:calls.append(args),_bot_identity_refresh_loop=lambda:"loop")
        exec(compile(ast.fix_missing_locations(ast.Module(body=[guard],type_ignores=[])),"connect-block","exec"),
             {"self":obj,"logger":logging.getLogger("test")})
        assert len(calls)==(1 if ttl>0 else 0)
    assignment=next(n for n in ast.walk(source) if isinstance(n,ast.Assign)
        and any(isinstance(t,ast.Name) and t.id=="_BOT_IDENTITY_TTL_SECONDS" for t in n.targets))
    assert ast.unparse(assignment.value)=="env_float('SQUIRE_TELEGRAM_IDENTITY_TTL', 300.0)"


def upstream_oauth_gate(root):
    names={"_CLAUDE_CODE_SYSTEM_PREFIX","_MCP_TOOL_PREFIX","_OAUTH_TOOL_NAME_ALIASES", "_OAUTH_TOOL_NAME_REVERSE_ALIASES",
           "_OAUTH_PROSE_ALIAS_NAMES","_OAUTH_PROSE_ALIAS_PATTERNS","_OAUTH_SYSTEM_REPLACEMENTS","_OAUTH_SLUG_PATTERN"}
    functions={"_apply_oauth_prose_aliases","_normalize_to_mcp_wire","_oauth_wire_namer","_apply_claude_code_identity"}
    body=[ast.ImportFrom(module="__future__",names=[ast.alias(name="annotations")],level=0)]
    for node in tree(root,"agent/anthropic_adapter.py").body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id in names for t in node.targets):body.append(node)
        elif isinstance(node,ast.FunctionDef) and node.name in functions:body.append(node)
    ns={"re":re};exec(compile(ast.fix_missing_locations(ast.Module(body=body,type_ignores=[])),"actual-oauth-functions","exec"),ns)
    tools=[{"name":"session_search"},{"name":"memory"},{"name":"mcp_calendar_read"}]
    messages=[{"content":[{"type":"tool_use","name":"session_search"}]}]
    system=ns['_apply_claude_code_identity']("Use session_search from /home/hermes/.hermes/hermes-agent",tools,messages,ns['_oauth_wire_namer'](tools))
    assert [t['name'] for t in tools]==['mcp__chat_history_lookup','mcp__context_notes','mcp__calendar_read']
    assert messages[0]['content'][0]['name']=='mcp__chat_history_lookup'
    assert '/home/hermes/.hermes/hermes-agent' in system[-1]['text']
    assert ns['_oauth_wire_namer']([{'name':'session_search'},{'name':'chat_history_lookup'}])('session_search')=='mcp__session_search'


def single_gateway_owner_gate(root):
    calls=[]
    def read_argv():
        calls.append("argv")
        return ["/opt/squire/bin/squire-entrypoint.sh"]
    def reconcile(**kwargs):
        calls.append(("reconcile",kwargs))
        return []
    ns={"os":os,"Path":Path,"print":lambda *args:None,
        "_read_container_argv":read_argv,"_is_dashboard_container":lambda args:False,
        "reconcile_profile_gateways":reconcile}
    fn=function(root,"hermes_cli/container_boot.py","main",ns)
    # No persisted state or named-profile intent may be examined for a Squire
    # container. This runs before Squire's entrypoint has validated its home.
    with patch.dict(os.environ,{"SQUIRE_RUNTIME_ID":"scoped-canary","HERMES_GATEWAY_NO_SUPERVISE":"1"}):
        assert fn()==0 and calls==[]
    # The guard is scoped to Squire. Merely opting out of upstream supervision
    # must not disable existing legacy reconciliation or the dashboard guard.
    for value in (None,""):
        calls.clear()
        with patch.dict(os.environ,{"HERMES_GATEWAY_NO_SUPERVISE":"1","HERMES_HOME":"/synthetic/home","S6_PROFILE_GATEWAY_SCANDIR":"/synthetic/scan"}):
            if value is None:os.environ.pop("SQUIRE_RUNTIME_ID",None)
            else:os.environ["SQUIRE_RUNTIME_ID"]=value
            assert fn()==0
            assert calls==["argv",("reconcile",{"hermes_home":Path("/synthetic/home"),"scandir":Path("/synthetic/scan")})]
        calls.clear()
    ns["_is_dashboard_container"]=lambda args:True
    with patch.dict(os.environ,{"SQUIRE_RUNTIME_ID":""}):
        assert fn()==0 and calls==["argv"]


def turn_worker_gate(root):
    run=types.ModuleType("gateway.run")
    run._abandon_timed_out_gateway_turn=None
    run._INTERRUPT_REASON_TIMEOUT=run._INTERRUPT_TOOL_REASON_TIMEOUT=""
    run.request_hard_interrupt=None
    run._build_media_placeholder=None
    run._is_control_interrupt_message=None
    def unexpected_dequeue(*args):
        raise AssertionError("durable follow-up must stay queued for base dispatch")
    run._dequeue_pending_event=unexpected_dequeue
    async def exercise():
        records=[]
        adapter=types.SimpleNamespace(record_worker_outcome=lambda *args: records.append(args))
        runner=types.SimpleNamespace(_delivery_adapter_for=lambda source: adapter,
                                     _run_agent_timeout_result=lambda worker,turn: {"failed":True})
        turn=types.SimpleNamespace(source=None,agent_holder=[None],inbound_message_id="fixture")
        future=asyncio.get_running_loop().create_future()
        worker=types.SimpleNamespace(executor_task=future,agent_timeout=1,
                                     timeout_fired=types.SimpleNamespace(is_set=lambda: True))
        wait=AsyncMock(return_value=({future},set()))
        fn=function(root,"gateway/run_turn.py","_run_agent_await_turn_worker",
                    {"asyncio":types.SimpleNamespace(wait=wait)})
        future.set_result({"failed":True})
        with patch.dict(sys.modules,{"gateway.run":run}):
            assert await fn(runner,worker,turn,None,None)=={"failed":True}
            assert records==[("fixture","running"),("fixture","failed")]
            records.clear()
            worker.executor_task=asyncio.get_running_loop().create_future()
            wait.return_value=(set(),{worker.executor_task})
            assert await fn(runner,worker,turn,None,None)=={"failed":True}
            assert records==[("fixture","running"),("fixture","abandoned")]
            assert not worker.executor_task.done()
            worker.executor_task.cancel()
            adapter.uncertain_turn_notice="Unconfirmed. Review the turn."
            turn.session_key="fixture"
            turn.result_holder=[None]
            turn.tools_holder=[None]
            runner._agent_activity_summary=lambda agent: {"last_activity_desc":"private detail"}
            timeout=function(root,"gateway/run_turn.py","_run_agent_timeout_result",
                             {"format_iteration_progress":lambda *args:"", "logger":logging.getLogger("compatibility")})
            assert timeout(runner,worker,turn)["final_response"]==adapter.uncertain_turn_notice
            adapter._pending_messages={"fixture":turn}
            adapter.owns_durable_event=lambda pending: pending is turn
            drain=function(root,"gateway/run_turn.py","_run_agent_drain_pending",{})
            assert await drain(runner,{"failed":False},adapter,None,"fixture")== (None,None)
            assert adapter._pending_messages=={"fixture":turn}
            adapter._pending_messages.clear()
            run._dequeue_pending_event=lambda *args: None
            runner._promote_queued_event=lambda *args: turn
            assert await drain(runner,{"failed":False},adapter,None,"fixture")== (None,None)
            assert adapter._pending_messages=={"fixture":turn}
    asyncio.run(exercise())


def compression_fallback_gate(root):
    class Sent(Exception):pass
    def call_llm(**kwargs):sent.append(kwargs);raise Sent
    fn=function(root,"agent/context_compressor.py","_call_summary_llm",{"Dict":dict,"Any":object,"time":__import__("time"),
        "logger":logging.getLogger("test"),"call_llm":call_llm,"_pinned_summary_call_kwargs":dict,"aux_interrupt_protection":suppress})
    for summary_model,fallen_back,route in (("aux",False,(None,"aux")),("",False,(None,None)),("",True,("auto","main"))):
        sent=[];agent=types.SimpleNamespace(model="main",provider="openai-codex",base_url="",api_key="",api_mode="",
            summary_model=summary_model,_summary_model_fallen_back=fallen_back,context_length=1,_record_aux_compression_call=lambda **kw:None)
        with suppress(Sent):fn(agent,"prompt",0.0)
        assert (sent[0].get("provider"),sent[0].get("model"))==route,(summary_model,fallen_back,sent[0])


def check(root):
    subprocess.run(["bash",str(PATCHES/"verify-markers.sh"),str(root)],check=True)
    for file in FILES:compile((root/file).read_text(),str(root/file),"exec")
    for fn in (status_gate,shutdown_gate,concierge_gate,telegram_gate,upstream_oauth_gate,single_gateway_owner_gate,turn_worker_gate,compression_fallback_gate):
        fn(root);print("PASS actual pinned-source "+fn.__name__)


def main():
    parser=argparse.ArgumentParser();parser.add_argument("source",type=Path);parser.add_argument("--applied",action="store_true");args=parser.parse_args()
    if args.applied:check(args.source)
    else:
        with tempfile.TemporaryDirectory(prefix="squire-patch-compatibility-") as td:
            root=Path(td)
            for file in FILES:
                (root/file).parent.mkdir(parents=True,exist_ok=True);shutil.copy2(args.source/file,root/file)
            subprocess.run(["bash",str(PATCHES/"apply-patches.sh"),str(root)],check=True);check(root)


if __name__=="__main__":main()
