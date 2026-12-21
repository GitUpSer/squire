"""Squire overlay registered through Hermes' supported module entry point."""
import hashlib
import json
import os
from .config import RuntimeConfig
from .store import Store

__version__="0.4.0"
GROUP_TOOLS=frozenset({"memory","squire_request_private_action"})


def register(ctx):
    if not os.environ.get("SQUIRE_RUNTIME_ID"):return  # Legacy Telegram stays on its existing path.
    scope=RuntimeConfig.from_env();store=Store(scope.database)
    from .onboarding import context as onboarding_context
    ctx.register_hook("pre_llm_call",onboarding_context)
    if scope.kind=="dm":
        from .guardrails.policy import register as register_guardrails
        register_guardrails(ctx)
    from .connections import register as register_connections
    register_connections(ctx,scope)
    from .adapter import SquireAdapter,_current_event,standalone_send
    registration=ctx.register_platform("squire","Squire",SquireAdapter,lambda:True,
        validate_config=lambda _:bool(os.environ.get("SQUIRE_RUNTIME_ID")),
        is_connected=lambda _:bool(os.environ.get("SQUIRE_RUNTIME_ID")),
        required_env=["SQUIRE_RUNTIME_ID"],allow_all_env="SQUIRE_SCOPED_ALLOW_ALL",
        env_enablement_fn=lambda:{"gateway_restart_notification":False,"typing_indicator":False},
        pii_safe=True,allow_update_command=False,max_message_length=32000,
        cron_deliver_env_var="SQUIRE_HOME_CHANNEL",standalone_sender_fn=standalone_send,
        validate_target_ref_fn=lambda target:target==scope.conversation_id)
    if registration is None:raise RuntimeError("Squire platform registration rejected")

    def current_event_id():
        event=_current_event.get()
        return event.metadata.get("squire_event_id") if event else None

    def ledger_event_id(kwargs):
        # Delegates, async delegations and cron inherit a copy of the context, so they see the parent's
        # event after its turn ends. The first ledgered turn_id owns the event; other callers are
        # detached background work and skip the ledger (no crash dedupe for them). turn_id alone, because
        # mid-turn compaction rotates session_id but keeps turn_id (which already embeds a uuid).
        # shortcut: execute_code RPC calls carry no turn_id, so a background agent's execute_code stays
        # on the strict path and is still vetoed after the parent turn ends; give RPC calls an identity if that bites.
        event=_current_event.get();active=current_event_id()
        caller=kwargs.get("turn_id")
        if not active or not caller:return active  # no hook identity: keep the strict ledger
        # metadata is shared by reference across copied contexts; dict.setdefault is atomic under the GIL.
        return active if event.metadata.setdefault("squire_owner",caller)==caller else None

    def pre_tool(tool_name,args=None,tool_call_id="",**kwargs):
        active=current_event_id()
        if active and active.startswith("approval:"):
            from .client import Broker
            try:
                authorized=Broker(scope).request("GET","/v1/approvals",timeout=3)
                if active[9:] not in {item["approval_id"] for item in authorized.get("approvals",[])}:
                    return {"action":"block","message":"The owner's private-action approval is no longer active."}
            except Exception:
                return {"action":"block","message":"Current approval could not be verified; no private action is authorized."}
        if scope.kind=="group" and tool_name not in GROUP_TOOLS:
            return {"action":"block","message":"This group agent cannot access private accounts, files, browsers, shells or external destinations. Request an owner-approved private action instead."}
        active=ledger_event_id(kwargs)
        if active:
            try:allowed=store.tool_start(tool_name,args or {},tool_call_id,event_id=active)
            except Exception:
                # Hermes isolates hook exceptions. Return a veto so an unrecorded
                # tool cannot run if the durable ledger is temporarily unavailable.
                return {"action":"block","message":"This tool could not be recorded safely. It was not run."}
            if not allowed:
                return {"action":"block","message":"This tool operation was already attempted or its turn has ended."}
    def post_tool(tool_name,args=None,tool_call_id="",**kwargs):
        active=ledger_event_id(kwargs)
        if active:store.tool_finish(tool_name,args or {},tool_call_id,event_id=active)
    ctx.register_hook("pre_tool_call",pre_tool)
    ctx.register_hook("post_tool_call",post_tool)

    def request_private_action(args,**kwargs):
        from .client import Broker,BrokerError
        if scope.kind!="group":return json.dumps({"error":"only approved groups can request private actions"})
        summary=str(args.get("summary","")).strip()
        if not summary or len(summary)>2000:return json.dumps({"error":"provide a bounded action description"})
        active=current_event_id()
        if not active or not store.execution_allowed(active):return json.dumps({"error":"an active group request is required"})
        key=hashlib.sha256((active+":"+summary).encode()).hexdigest()
        try:return json.dumps(Broker(scope).request("POST","/v1/approvals",{"request_key":key,"summary":summary}))
        except BrokerError:return json.dumps({"error":"approval service unavailable; no action has been authorized"})
    ctx.register_tool(name="squire_request_private_action",toolset="squire-group",
        schema={"name":"squire_request_private_action","description":"Ask the sponsoring owner to approve a specific private action. Approval does not release its result to this group; the owner must separately choose what to share.","parameters":{"type":"object","properties":{"summary":{"type":"string","maxLength":2000}},"required":["summary"],"additionalProperties":False}},
        handler=request_private_action,check_fn=lambda:scope.kind=="group")
