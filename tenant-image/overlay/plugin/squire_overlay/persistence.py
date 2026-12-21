"""Keep the private agent on its task and talking: an agent-settable /goal and a silence nudge."""
import json
import time
from . import adapter

NUDGE="\n\n[The user hasn't heard from you in a while: say in a few words what you're doing, then continue.]"
QUIET_SECONDS=300
NUDGES_PER_TURN=2


def set_goal(args,session_id="",**kwargs):
    # session_id is the calling agent's own (model_tools passes agent.session_id): the gateway session
    # whose post-turn hook judges this goal. A delegate's call lands on its own unjudged session.
    from hermes_cli.goals import GoalManager
    goal=str((args or {}).get("goal") or "").strip()
    if not session_id:return json.dumps({"error":"no active session"})
    if len(goal)>2000:return json.dumps({"error":"keep the goal under 2000 characters"})
    manager=GoalManager(session_id)
    if not goal:
        manager.clear();return json.dumps({"status":"cleared"})
    state=manager.set(goal)
    return json.dumps({"status":"set","goal":state.goal,"max_turns":state.max_turns})


def _parent(session_id):
    # Only the conversation's own agent: delegates, cron and review forks are not in _running_agents.
    agents=getattr(getattr(adapter._live,"gateway_runner",None),"_running_agents",None) or {}
    return bool(session_id) and any(getattr(agent,"session_id",None)==session_id for agent in list(agents.values()))


def heard(session_id="",**kwargs):
    if _parent(session_id):adapter._live.last_heard=time.monotonic()


_turn={"id":None,"start":0.0,"count":0}


def nudge(result=None,session_id="",turn_id="",**kwargs):
    if not isinstance(result,str) or not _parent(session_id):return None
    now=time.monotonic()
    if _turn["id"]!=turn_id:_turn.update(id=turn_id,start=now,count=0)  # the clock starts no earlier than the turn
    if _turn["count"]>=NUDGES_PER_TURN or now-max(adapter._live.last_heard,_turn["start"])<QUIET_SECONDS:return None
    _turn.update(start=now,count=_turn["count"]+1)
    return result+NUDGE


def register(ctx):
    ctx.register_tool(name="squire_set_goal",toolset="squire-connections",handler=set_goal,
        schema={"name":"squire_set_goal","description":"Set a standing goal for this conversation so you keep working on it across turns: after each of your replies a judge checks the goal and, if it is not done, starts your next turn (up to 20). Set one for any task that needs more than a few steps; it replaces any current goal. Call with an empty goal to clear it once the task is done or abandoned. The owner can stop it with /goal pause or /goal clear.",
            "parameters":{"type":"object","properties":{"goal":{"type":"string","maxLength":2000,"description":"The finished outcome, concrete enough to check. Empty clears the goal."}},"required":["goal"],"additionalProperties":False}})
    ctx.register_hook("on_interim_message",heard)
    ctx.register_hook("transform_tool_result",nudge)
