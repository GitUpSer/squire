"""Agent tools for the owner's connected services. The vault decides; these only ask."""
import json
import os
import urllib.error
import urllib.request

DASHBOARD=os.environ.get("SQUIRE_DASHBOARD_URL","https://app.thesquire.co/dashboard")
RULES=f" What is allowed is decided by the owner in their Squire dashboard, never by you. When the result is approval_required, tell the owner to review and approve it at {DASHBOARD}, then call squire_action_status with the approval_id; do not retry the action. When it is denied, the owner has not enabled it: say so and point them to {DASHBOARD}."
TEXT={"type":"string"}
NAMES={"type":"array","items":{"type":"string"}}


def vault(method,path,payload=None):
    request=urllib.request.Request(f"http://127.0.0.1:{os.environ.get('SQUIRE_VAULT_AGENT_PORT','8082')}{path}",method=method,data=json.dumps(payload).encode() if payload is not None else None,headers={"Content-Type":"application/json"})
    try:
        # No proxy: this is loopback only. The vault serialises provider calls, hence the long timeout.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request,timeout=120) as response:
            result=json.loads(response.read(4*1024*1024))
    except urllib.error.HTTPError as exc:
        result={"status":"error","message":"Unknown approval id." if exc.code==404 else f"The connections service refused the request ({exc.code}). No action was taken."}
    except (OSError,ValueError) as exc:
        if isinstance(getattr(exc,"reason",exc),TimeoutError):
            # The vault may still finish a write it already started; never invite a retry.
            result={"status":"unknown","message":f"No answer in time. The action may or may not have happened. Do not retry; ask the owner to check Activity at {DASHBOARD}."}
        else:result={"status":"unavailable","message":"Connections are not available right now. No action was taken."}
    if isinstance(result,dict) and result.get("status")=="approval_required":
        result["message"]=f"The owner must approve this first. Tell them to review and approve it at {DASHBOARD}. Do not retry the action; call squire_action_status with this approval_id to learn the outcome."
    if isinstance(result,dict) and result.get("status")=="unknown" and "message" not in result:
        result["message"]=f"The service did not confirm this. It may or may not have happened. Do not retry; ask the owner to check Activity at {DASHBOARD}."
    return json.dumps(result)


def operate(prefix,resource_key):
    def handler(args,**kwargs):
        params={key:value for key,value in (args or {}).items() if value is not None}
        action=params.pop("action","");resource=params.pop(resource_key,"")
        if action=="list":return vault("GET","/capabilities")
        return vault("POST","/op",{"action":f"{prefix}.{action}","resource":resource,"params":params})
    return handler


def action_status(args,**kwargs):
    approval=str((args or {}).get("approval_id",""))
    # Only a well-formed id reaches the URL path.
    if len(approval)!=32 or not all(char in "0123456789abcdef" for char in approval):return json.dumps({"status":"error","message":"Unknown approval id."})
    return vault("GET","/op/"+approval)


TOOLS=(
    ("squire_calendar",operate("calendar","calendar"),"Read or create events on the owner's connected Google Calendar. action=list shows which calendars and actions are enabled (use a calendar id from it); read_events needs calendar, time_min, time_max (RFC 3339) and optional q; create_event needs calendar, summary, start, end (RFC 3339) and optional time_zone, description, location, recurrence, attendees. Events cannot be edited or deleted. Adding attendees sends them invitations and needs the owner's separate Invite guests permission."+RULES,
     {"action":{"type":"string","enum":["list","read_events","create_event"]},"calendar":TEXT,"time_min":TEXT,"time_max":TEXT,"q":TEXT,"summary":TEXT,"start":TEXT,"end":TEXT,"time_zone":TEXT,"description":TEXT,"location":TEXT,"recurrence":NAMES,"attendees":NAMES}),
    ("squire_github",operate("github","repo"),"Read issues and pull requests, or edit issues, in the owner's connected GitHub repositories. action=list shows which repositories and actions are enabled; read needs repo (owner/name), kind (issues, pulls or issue), with number for a single issue and optional state; update_issue needs repo, number and any of title, body, labels, assignees; close_issue needs repo, number and state (closed or open). Pull requests are read-only."+RULES,
     {"action":{"type":"string","enum":["list","read","update_issue","close_issue"]},"repo":TEXT,"kind":{"type":"string","enum":["issues","pulls","issue"]},"number":{"type":"integer"},"state":{"type":"string","enum":["open","closed","all"]},"title":TEXT,"body":TEXT,"labels":NAMES,"assignees":NAMES}),
)


def register(ctx,scope):
    if scope.kind!="dm":return  # Groups never reach an owner's private accounts.
    for name,handler,description,properties in TOOLS:
        ctx.register_tool(name=name,toolset="squire-connections",handler=handler,
            schema={"name":name,"description":description,"parameters":{"type":"object","properties":properties,"required":["action"],"additionalProperties":False}})
    ctx.register_tool(name="squire_action_status",toolset="squire-connections",handler=action_status,
        schema={"name":"squire_action_status","description":"Check a calendar or GitHub action that was waiting for the owner's approval: pending, done, failed, denied, expired, cancelled, stale (the issue changed; ask again) or unknown (do not retry)."+RULES,"parameters":{"type":"object","properties":{"approval_id":TEXT},"required":["approval_id"],"additionalProperties":False}})
