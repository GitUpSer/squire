"""The owner only hears from their agent, in plain words: no goal machinery, banners or stray attachments."""
import asyncio
import json
import types
import pytest
from test_runtime import event


def _sent(adapter):
    with adapter.store.db() as db:return [json.loads(row[0])["text"] for row in db.execute("SELECT payload FROM outbox ORDER BY created")]


def _judged(monkeypatch,verdicts,max_turns=20):
    """Real GoalManager decision messages for a sequence of judge verdicts."""
    from hermes_cli import goals
    replies=iter(verdicts)
    monkeypatch.setattr(goals,"judge_goal",lambda *a,**k:next(replies))
    manager=goals.GoalManager("judged");manager.set("Ship it",max_turns=max_turns)
    return [manager.evaluate_after_turn("reply")["message"] for _ in verdicts]


def _upstream_notices(monkeypatch):
    from agent.i18n import t
    from hermes_cli import goals
    from hermes_cli.goal_command import dispatch_goal_command
    ok=("continue","not finished",False,None,False)
    notices=_judged(monkeypatch,[ok])  # ↻ Continuing toward goal
    notices+=_judged(monkeypatch,[("blocked","needs the owner's answer",False,None,False)])
    notices+=_judged(monkeypatch,[("done","shipped",False,None,False)])
    notices+=_judged(monkeypatch,[("continue","judge error: Timeout",False,None,True)]*goals.DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES)[-1:]
    notices+=_judged(monkeypatch,[("continue","not JSON",True,None,False)]*goals.DEFAULT_MAX_CONSECUTIVE_PARSE_FAILURES)[-1:]
    notices+=_judged(monkeypatch,[("wait","delegation running",False,{"seconds":60},False)])
    manager=goals.GoalManager("commands")
    # The gateway renders /goal replies through agent.i18n.t (gateway/slash_commands_goals.py).
    run=lambda arg:dispatch_goal_command(manager,arg,authorize_gate=lambda:None,render=lambda key,default,**v:t(key,**v)).output
    notices+=[run("Ship it"),run("pause"),run("resume"),run("clear")]
    manager.set("Ship it");manager.add_gate("false",max_retries=1)
    notices+=[manager.evaluate_after_turn("reply")["message"] for _ in range(2)]  # gate failed, then exhausted
    assert [n[:3] for n in notices]==["↻ C","🚫 G","✓ G","⏸ G","⏸ G","⏳ G","⊙ G","⏸ G","▶ G","✓ G","✗ Q","⏸ G"]
    return notices


@pytest.mark.asyncio
async def test_machinery_notices_never_reach_the_owner(hermes,scope,monkeypatch,caplog):
    import logging
    from agent.i18n import t
    from gateway.config import PlatformConfig
    from squire_overlay.adapter import SquireAdapter,KEEP_GOING,FRESH_START
    notices=_upstream_notices(monkeypatch)
    assert len(notices)==12 and all(notices)
    budget=_judged(monkeypatch,[("continue","not finished",False,None,False)]*2,max_turns=2)
    assert budget[-1].startswith("⏸ Goal paused — 2/2 turns used")
    session="◆ Model: gpt-5.5\n◆ Provider: openai-codex\n◆ Context: 272K tokens"
    resets=[f"{t('gateway.reset.header_default')}\n\n{session}{t('gateway.reset.tip',tip='/copy [N]')}",t("gateway.reset.header_new"),t("gateway.reset.header_titled",title="Taxes")]
    switched="\n".join([t("gateway.model.switched",model="gpt-5.5"),t("gateway.model.provider_label",provider="OpenAI Codex"),
        t("gateway.model.warning_prefix",warning="No tool calling"),t("gateway.model.session_only_hint")])
    adapter=SquireAdapter(PlatformConfig())
    caplog.set_level(logging.INFO,logger="squire_overlay.adapter")
    for text in notices:assert (await adapter.send(scope.conversation_id,text)).success
    assert _sent(adapter)==[]
    hidden=[r for r in caplog.records if r.getMessage().startswith("Squire hid a goal notice")]
    failing=[r for r in caplog.records if r.levelno==logging.WARNING and "judge is failing" in r.getMessage()]
    assert len(hidden)==len(notices) and any("🚫 Goal judged unachievable" in r.getMessage() for r in hidden)
    assert len(failing)==2  # judge API errors and unparseable verdicts reach operators
    for text in [budget[-1],*resets,switched,"Here's the plan: Goal paused until Monday."]:await adapter.send(scope.conversation_id,text)
    assert _sent(adapter)==[KEEP_GOING,FRESH_START,FRESH_START,FRESH_START,"Done — I've switched models.\nWarning: No tool calling","Here's the plan: Goal paused until Monday."]


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_text",["no","stop","Yes, go ahead"])
async def test_the_agent_not_the_adapter_decides_whether_a_paused_goal_resumes(hermes,scope,monkeypatch,owner_text):
    import model_tools
    from gateway.config import PlatformConfig
    from hermes_cli import goals
    from squire_overlay.adapter import SquireAdapter
    adapter=SquireAdapter(PlatformConfig())
    adapter.gateway_runner=types.SimpleNamespace(session_store=types.SimpleNamespace(peek_session_id=lambda key:"sess-1"))
    monkeypatch.setattr(adapter.broker,"flush",lambda store:False)
    monkeypatch.setattr(goals,"judge_goal",lambda *a,**k:("blocked","needs the owner's answer",False,None,False))
    manager=goals.GoalManager("sess-1");manager.set("Ship it");manager.evaluate_after_turn("Should I publish it?")
    seen=[]
    async def handler(message):
        seen.append(goals.GoalManager("sess-1").state.status)
        return "ok"
    adapter.set_message_handler(handler)
    reply=event(scope);reply["payload"]["text"]=owner_text
    adapter.store.accept([reply],scope)
    await adapter.connect()
    try:
        for _ in range(100):
            if seen:break
            await asyncio.sleep(.05)
    finally:await adapter.disconnect()
    assert seen==["paused"]  # a "no" never silently re-arms the hidden loop
    # Per the rules the agent re-sets the goal when the owner says go on; that re-activates it.
    assert json.loads(model_tools.handle_function_call("squire_set_goal",{"goal":"Ship it"},session_id="sess-1"))["status"]=="set"
    state=goals.GoalManager("sess-1").state
    assert state.status=="active" and state.turns_used==0


@pytest.mark.asyncio
async def test_paths_in_prose_stay_text_and_media_tags_still_attach(hermes,scope,tmp_path):
    from gateway.config import PlatformConfig
    from gateway.platforms.base import BasePlatformAdapter
    from squire_overlay.adapter import SquireAdapter
    scripts=tmp_path/"scripts";scripts.mkdir()
    (scripts/"report.md").write_text("x");(scripts/"summary.pdf").write_bytes(b"%PDF")
    # The two founder sentences: upstream strips the path out of the text and attaches the file.
    said=[f"I pulled the numbers from {scripts}/report.md: revenue is up.",f"The full summary is here: {scripts}/summary.pdf"]
    for text in said:assert BasePlatformAdapter.extract_local_files(text)[0]
    adapter=SquireAdapter(PlatformConfig())
    source=adapter.build_source(chat_id=scope.conversation_id,chat_type="dm")
    from gateway.platforms.event import MessageEvent
    message=MessageEvent(text="hi",source=source)
    for text in said:
        out=await adapter._extract_response_content(text,message,"k",is_ephemeral_response=False)
        assert out.text_content==text and not out.local_files and not out.media_files
    # The form the rules teach: MEDIA:/absolute/path on its own line.
    out=await adapter._extract_response_content(f"Here's the summary.\nMEDIA:{scripts}/summary.pdf",message,"k",is_ephemeral_response=False)
    assert out.media_files==[(f"{scripts}/summary.pdf",False)] and out.text_content=="Here's the summary."


def test_cron_jobs_delivering_to_squire_carry_the_rules(hermes):
    import yaml
    from pathlib import Path
    from agent.system_prompt import platform_hint
    from gateway.session_context import _VAR_MAP
    managed=yaml.safe_load((Path(__file__).resolve().parents[1]/"managed"/"config.yaml").read_text())
    rules=managed["platform_hints"]["squire"]["append"]
    assert "never repeat open questions" in rules and "MEDIA:/absolute/path on its own line" in rules
    token=_VAR_MAP["HERMES_CRON_AUTO_DELIVER_PLATFORM"].set("squire")
    try:hint=platform_hint(types.SimpleNamespace(platform="cron",_platform_hint_overrides=managed["platform_hints"]))
    finally:_VAR_MAP["HERMES_CRON_AUTO_DELIVER_PLATFORM"].reset(token)
    assert rules in hint
