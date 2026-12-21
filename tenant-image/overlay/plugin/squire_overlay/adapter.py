"""Hermes public platform adapter backed by Squire's durable scoped transport."""
from __future__ import annotations
import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import hmac
from urllib.parse import quote,urlsplit
from datetime import datetime,timezone
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType, ProcessingOutcome
from .config import RuntimeConfig
from .store import Store,expired
from .client import Broker,BrokerError

_current_event=contextvars.ContextVar("squire_event",default=None)
_final_send=contextvars.ContextVar("squire_final_send",default=False)
log=logging.getLogger(__name__)
_STALL_NOTICE_GRACE_SECONDS=10
_live=None  # the connected gateway adapter, read by the silence-nudge hooks
# Upstream wake notices tell the agent to stay quiet or stop; on Squire it should report and keep going.
_NOTICE_REWRITES=(
    ("If a result does not change the current conclusion, absorb it silently.","If this moves the task forward, tell the user in one line, then take the next step."),
    ("If you are still waiting on siblings, end your turn after acting on this one.","If you are still waiting on siblings, do not redo their work; after acting on this one, keep going with whatever else the task needs."),
)
_GOAL_CONTINUATION="[Continuing toward your standing goal"
# Owner-facing text from upstream machinery (hermes_cli/goals.py + goal_command.py, the /new and /model
# replies): the owner only ever hears from the agent, in plain words. Prefixes are pinned by tests.
_GOAL_NOTICES=("↻ Continuing toward goal","🚫 Goal judged unachievable","⏸ Goal paused","✓ Goal achieved",
    "⏳ Goal parked","✗ Quality gate failed","▶ Goal resumed","⊙ Goal set","✓ Goal cleared.")
_BUDGET_PAUSE=re.compile(r"⏸ Goal paused — \d+/\d+ turns used")
_RESET_HEADERS=("✨ Session reset!","✨ New session started")
_MODEL_SWITCHED=re.compile(r"Model switched to `([^`]+)`")
KEEP_GOING="I've been working on this for a while — want me to keep going? Just reply and I'll continue."
FRESH_START="Fresh start — what would you like to work on?"


def plain(text):
    """The owner-facing form of an outgoing message; None hides it."""
    if _BUDGET_PAUSE.match(text):return KEEP_GOING
    if text.startswith(_GOAL_NOTICES):return None
    if text.startswith(_RESET_HEADERS):return FRESH_START
    model=_MODEL_SWITCHED.match(text)
    return f"Done — I'm using {model[1]} now." if model else text


def model_configured(config):
    if any(os.environ.get(key) for key in ("ANTHROPIC_API_KEY","OPENAI_API_KEY","OPENROUTER_API_KEY")):return True
    # Imported provider credentials remain in their existing isolated runtime.
    # Readiness here means configured, not a claim of a successful model request.
    try:
        from hermes_cli.runtime_provider import resolve_runtime_provider
        resolved=resolve_runtime_provider()
        return bool(resolved.get("api_key") or resolved.get("access_token"))
    except Exception:return False


def resolved_owner_provider(config):
    """Compare the gateway's effective route with its selected private credential."""
    if config.kind != "dm":return None
    try:
        import yaml
        from dotenv import dotenv_values
        from hermes_cli.runtime_provider import resolve_runtime_provider
        model=yaml.safe_load((config.home/"config.yaml").read_text()).get("model",{})
        if not isinstance(model,dict):return None
        selected=model.get("provider")
        if selected not in {"anthropic","openai","openai-codex"}:return None
        # Resolution occurs in the gateway at startup, never in the heartbeat.
        effective=resolve_runtime_provider()
        allowed={selected,"custom"} if selected=="openai" else {selected}
        if effective.get("provider") not in allowed or effective.get("api_mode")=="codex_app_server":return None
        if selected=="openai-codex":
            auth=json.loads((config.home/"auth.json").read_text())
            entry=auth.get("providers",{}).get("openai-codex",{})
            key=entry.get("tokens",{}).get("access_token")
            host="chatgpt.com"
        else:
            values=dotenv_values(config.home/".env",interpolate=False)
            key=values.get("ANTHROPIC_API_KEY" if selected=="anthropic" else "OPENAI_API_KEY")
            host="api.anthropic.com" if selected=="anthropic" else "api.openai.com"
        actual=effective.get("api_key") or effective.get("access_token")
        base=urlsplit(effective.get("base_url") or "")
        if not isinstance(key,str) or not key or not isinstance(actual,str) or not hmac.compare_digest(key,actual):return None
        if base.scheme!="https" or base.hostname!=host or base.username or base.password:return None
        return "chatgpt" if selected=="openai-codex" else selected
    except Exception:return None


class SquireAdapter(BasePlatformAdapter):
    uncertain_turn_notice="I couldn’t confirm that this request finished. I’ve paused queued work. Please ask the pilot operator to review the interrupted turn."
    supports_async_delivery=True
    supports_inchannel_continuable=True
    splits_long_messages=False

    def __init__(self,config):
        config.extra["group_sessions_per_user"]=False
        config.extra["thread_sessions_per_user"]=False
        super().__init__(config,Platform("squire"))
        self.scope=RuntimeConfig.from_env();self.store=Store(self.scope.database);self.broker=Broker(self.scope)
        self._tasks=[];self._completion=None;self._send_counts={};self.last_heard=time.monotonic();self._parked_goal=None

    async def connect(self,*,is_reconnect=False):
        if self._running:return True
        self._running=True
        global _live;_live=self
        from .media import cleanup
        await asyncio.to_thread(cleanup,self.scope)
        self._model_ready=await asyncio.to_thread(model_configured,self.scope)
        self._owner_provider=await asyncio.to_thread(resolved_owner_provider,self.scope) if self._model_ready else None
        self.store.recover()
        self.store.mark_runtime(self.scope.generation,True,self._model_ready,self._owner_provider)
        self._tasks=[asyncio.create_task(self._inbox_loop()),asyncio.create_task(self._outbox_loop()),asyncio.create_task(self._media_cleanup_loop())]
        if self.scope.kind=="dm":self._tasks.append(asyncio.create_task(self._approvals_loop()))
        return True

    async def disconnect(self):
        self._running=False;self.store.mark_runtime(self.scope.generation,False,False)
        for task in self._tasks:task.cancel()
        await asyncio.gather(*self._tasks,return_exceptions=True)
        # Executing turns remain running; next process marks them uncertain.

    async def _persist(self,operation,*args,**kwargs):
        while True:
            try:return operation(*args,**kwargs)
            except sqlite3.OperationalError:
                log.warning("Squire durable storage unavailable during %s",operation.__name__)
                await asyncio.sleep(1)

    def _message_event(self,envelope):
        payload=envelope["payload"]
        source=self.build_source(chat_id=self.scope.conversation_id,chat_name="Private Squire" if self.scope.kind=="dm" else "Approved group",chat_type=self.scope.kind,user_id=envelope["sender_id"],message_id=envelope["provider_message_id"])
        text=payload.get("text","")
        if self.scope.kind=="group" and text.lstrip().lower().startswith("!squire "):text=text.lstrip()[8:]
        event=MessageEvent(text=text,source=source,user_id=envelope["sender_id"],message_id=envelope["event_id"],reply_to_message_id=payload.get("reply_to"),timestamp=datetime.fromtimestamp(envelope["timestamp"],timezone.utc),metadata={"squire_event_id":envelope["event_id"],"squire_provider_message_id":envelope["provider_message_id"]},allow_gateway_control=self.scope.kind=="dm")
        event.metadata["squire_expires_at"]=payload["expires_at"]
        if envelope["event_id"].startswith("approval:"):event.metadata["squire_approval_id"]=envelope["event_id"][9:]
        return event

    def owns_durable_event(self,event):
        return event is not None and event.metadata.get("squire_event_id")==event.message_id and bool(event.message_id)

    async def allow_durable_dispatch(self,event,*,background=False):
        if not self.owns_durable_event(event):
            return "squire_event_id" not in event.metadata
        if not await self._persist(self.store.execution_allowed,event.message_id,require_head=background):
            if background:
                await self._persist(self.store.defer,event.message_id)
            return False
        if expired(event.metadata.get("squire_expires_at",0)):
            await self._finish_turn(event,False,cancelled=True,reason="gateway_delivery_expired")
            return False
        return True

    async def _process_message_background(self,event,session_key):
        # A native drain task inherits the preceding task's context when it
        # spawns. The event this task actually owns must drive tools and sends.
        owned=self.owns_durable_event(event)
        token=_current_event.set(event if owned else None)
        try:
            await super()._process_message_background(event,session_key)
            if owned and "squire_recorded_outcome" not in event.metadata:
                # A drained event may have no inbox waiter of its own.
                await self._finish_turn(event,False,reason="gateway_completion_missing")
        finally:
            _current_event.reset(token)

    async def handle_message(self,event):
        if event.internal and isinstance(event.text,str):
            for old,new in _NOTICE_REWRITES:event.text=event.text.replace(old,new)
        return await super().handle_message(event)

    def _spawn_drain_task(self,pending_event,session_key):
        # Upstream queues a goal continuation ahead of user messages, but the owner's messages wait in
        # the durable inbox until this session is idle. Park it; the inbox loop resumes it once the
        # inbox is empty, and a newer continuation (the judge after the owner's turn) replaces it.
        if ((pending_event.text or "").startswith(_GOAL_CONTINUATION) and not pending_event.internal
                and "squire_event_id" not in pending_event.metadata):
            self._parked_goal=(pending_event,session_key);return
        super()._spawn_drain_task(pending_event,session_key)

    def _goal_active(self,session_key):
        # The owner may have run /goal clear or /goal pause (a command, no judge) while it was parked.
        from hermes_cli.goals import GoalManager
        session_id=self.gateway_runner.session_store.peek_session_id(session_key)
        return bool(session_id) and GoalManager(session_id).is_active()

    def _resume_paused_goal(self,session_key):
        # A judge pause (owner input needed, or out of turns) ends on the agent's question; the owner's
        # reply is the answer, so it resumes the goal. An explicit /goal pause stays paused.
        from hermes_cli.goals import GoalManager
        session_id=self.gateway_runner.session_store.peek_session_id(session_key)
        goal=GoalManager(session_id) if session_id else None
        if goal and goal.state and goal.state.status=="paused" and goal.state.paused_reason!="user-paused":goal.resume()

    async def _dispatch_inline_reply(self,event,*,log_cmd=None):
        token=_current_event.set(event if self.owns_durable_event(event) else None)
        try:
            if await self.allow_durable_dispatch(event):
                await super()._dispatch_inline_reply(event,log_cmd=log_cmd)
        finally:
            _current_event.reset(token)

    async def _inbox_loop(self):
        while self._running:
            await self._persist(self.store.mark_runtime,self.scope.generation,True,self._model_ready,self._owner_provider)
            if not self._message_handler or not self._model_ready:
                await asyncio.sleep(1);continue
            # Hermes releases its guard after the completion hook and cleanup.
            # A new durable turn must never enter its in-memory busy queue.
            busy=[key for key in self._active_sessions if not self._session_task_is_stale(key)]
            if busy:
                # Goal continuations and background-result turns run outside _await_completion;
                # the owner's /approve, /stop and clarify answers must still reach them.
                for key in busy:await self._pump_control(key)
                await asyncio.sleep(.25);continue
            envelope=await self._persist(self.store.claim)
            if not envelope:
                if self._parked_goal:
                    parked,self._parked_goal=self._parked_goal,None
                    try:
                        if await asyncio.to_thread(self._goal_active,parked[1]):super()._spawn_drain_task(*parked)
                    except Exception:log.warning("Squire could not resume the standing goal",exc_info=True)
                await asyncio.sleep(.25);continue
            try:
                if expired(envelope["payload"].get("expires_at",0)):
                    await self._persist(self.store.cancel,envelope["event_id"]);continue
                event=self._message_event(envelope)
            except Exception:
                log.warning("Squire discarded an invalid stored event before gateway dispatch")
                await self._persist(self.store.cancel,envelope["event_id"]);continue
            if envelope["event_id"].startswith("approval:"):
                try:
                    authorized=await asyncio.to_thread(self.broker.request,"GET","/v1/approvals",timeout=3)
                    if envelope["event_id"][9:] not in {item["approval_id"] for item in authorized.get("approvals",[])}:
                        await self._persist(self.store.cancel,envelope["event_id"]);continue
                except Exception:
                    await self._persist(self.store.defer,envelope["event_id"]);await asyncio.sleep(3);continue
            payload=envelope["payload"]
            token=_current_event.set(event);self._completion=(event.message_id,asyncio.Event())
            dispatch_started=False
            try:
                if payload.get("media"):
                    from .media import attach
                    try:
                        await asyncio.to_thread(attach,self.broker,self.scope,event,payload["media"])
                    except BrokerError as exc:
                        if exc.status in {429,500,502,503,504}:
                            await self._persist(self.store.defer,envelope["event_id"]);await asyncio.sleep(3);continue
                        await self.send(event.source.chat_id,"I couldn’t retrieve that attachment. Please resend it; the pilot accepts files up to 10 MB and retrieves them within 24 hours.")
                        await self._persist(self.store.finish,envelope["event_id"],True);continue
                if event.reply_to_message_id:
                    try:
                        context=await asyncio.to_thread(self.broker.request,"GET","/v1/reply-context/"+quote(event.message_id,safe=""),timeout=3)
                    except BrokerError:
                        context={}
                    reply_text=context.get("text")
                    if isinstance(reply_text,str) and reply_text:
                        event.reply_to_text=reply_text
                        event.reply_to_is_own_message=True
                if expired(payload["expires_at"]):
                    await self._persist(self.store.cancel,envelope["event_id"]);continue
                if any(not self._session_task_is_stale(key) for key in self._active_sessions):
                    await self._persist(self.store.defer,envelope["event_id"]);continue
                if self.scope.kind=="dm" and not envelope["event_id"].startswith("approval:") and not event.text.lstrip().startswith("/"):
                    try:await asyncio.to_thread(self._resume_paused_goal,self._event_session_key(event))
                    except Exception:log.warning("Squire could not resume the paused goal",exc_info=True)
                dispatch_started=True
                await self.handle_message(event)
                if not event._gateway_accepted:
                    await self._finish_turn(event,False,terminal_failure=True,reason="gateway_dispatch_failed")
                else:
                    await self._await_completion(event)
            except asyncio.CancelledError:raise
            except Exception:
                await self._finish_turn(event,False,terminal_failure=not dispatch_started,reason="gateway_dispatch_failed")
            finally:
                _current_event.reset(token);self._completion=None

    async def _await_completion(self,event):
        # Ordinary turns stay FIFO. Owner control replies must reach Hermes while
        # an action waits for approval/clarification, or both sides deadlock.
        _,completion=self._completion
        session_key=self._event_session_key(event)
        owner=self._session_tasks.get(session_key)
        from gateway.run import _float_env
        timeout=_float_env("HERMES_AGENT_TIMEOUT",1800)
        started=time.monotonic()
        # Let Hermes' inactivity watchdog and error delivery run first.
        notice_after=timeout+_STALL_NOTICE_GRACE_SECONDS
        next_notice_check=started+notice_after
        while not completion.is_set():
            owner_exited=owner.done() if owner is not None else session_key not in self._active_sessions
            if owner_exited:
                # The upstream hook is best effort. Once its task has exited,
                # keep the ambiguous turn fenced and report the interruption.
                await self._finish_turn(event,False,reason="gateway_completion_missing")
                return
            current=time.monotonic()
            if timeout>0 and current>=next_notice_check:
                if self._idle_seconds(session_key,current-started)>=notice_after:
                    await self._persist(self.store.notify_waiting,event.message_id)
                next_notice_check=current+2
            await self._pump_control(session_key)
            try:await asyncio.wait_for(completion.wait(),timeout=.2)
            except asyncio.TimeoutError:pass

    async def _pump_control(self,session_key):
        if self.scope.kind!="dm":return
        clarify=False
        try:
            from tools.clarify_gateway import get_pending_for_session
            clarify=get_pending_for_session(session_key,include_choice_prompts=True) is not None
        except Exception:pass
        def is_control(envelope):
            text=envelope["payload"].get("text","")
            if not isinstance(text,str) or envelope["event_id"].startswith("approval:"):return False
            text=text.strip()
            command=text.split(maxsplit=1)[0].lower() if text else ""
            return command in {"/approve","/deny","/stop","/cancel"} or clarify
        control=await self._persist(self.store.claim_control,is_control)
        if not control:return
        try:
            if expired(control["payload"].get("expires_at",0)):
                await self._persist(self.store.cancel,control["event_id"]);return
            reply=self._message_event(control)
        except Exception:
            await self._persist(self.store.cancel,control["event_id"]);return
        token=_current_event.set(reply)
        try:
            await self.handle_message(reply)
            # The inline control path does not fire processing hooks.
            if not reply._gateway_accepted:await self._persist(self.store.finish,control["event_id"],True)
        except Exception:await self._finish_turn(reply,False,reason="gateway_dispatch_failed")
        finally:_current_event.reset(token)

    def _idle_seconds(self,session_key,elapsed):
        # Notify only. A live task still owns the conversation and may have
        # run tools, so a late reply remains valid and work is never replayed.
        agents=getattr(self.gateway_runner,"_running_agents",None) or {}
        agent=agents.get(session_key)
        try:return float(agent.get_activity_summary()["seconds_since_activity"])
        except Exception:return elapsed

    def record_worker_outcome(self,event_id,outcome):
        # The pinned runner records whether the actual worker future settled.
        # Session cleanup and synthetic watchdog replies do not establish this.
        event=_current_event.get()
        if event is not None and event.message_id==event_id:
            event.metadata["squire_worker_outcome"]=outcome

    async def _finish_turn(self,event,success,**options):
        event_id=event.metadata.get("squire_event_id",event.message_id)
        return await self._persist(self.store.finish,event_id,success,**options)

    async def on_processing_complete(self,event,outcome):
        event_id=event.metadata.get("squire_event_id",event.message_id)
        worker=event.metadata.get("squire_worker_outcome")
        reason=getattr(event,"_gateway_completion_reason",None)
        settled=worker in {"finished","failed"} or (worker is None and not getattr(event,"_heartbeat_execution_started",False))
        if worker=="abandoned":
            state=await self._finish_turn(event,False,reason="gateway_executor_abandoned")
        elif event.metadata.get("squire_delivery_expired",False):
            state=await self._finish_turn(event,False,cancelled=settled,reason="gateway_delivery_expired")
        elif outcome==ProcessingOutcome.CANCELLED or reason=="gateway_cancelled":
            state=await self._finish_turn(event,False,cancelled=settled and outcome==ProcessingOutcome.CANCELLED,reason="gateway_cancelled")
        elif worker=="running":
            state=await self._finish_turn(event,False,reason="gateway_completion_missing")
        elif worker=="failed" or outcome==ProcessingOutcome.FAILURE:
            terminal=settled and (worker=="failed" or reason in {"gateway_handler_failed","gateway_delivery_failed"})
            if reason not in {"gateway_handler_failed","gateway_delivery_failed"}:
                reason="gateway_handler_failed" if worker=="failed" else "gateway_completion_missing"
            state=await self._finish_turn(event,False,terminal_failure=terminal,reason=reason,
                                          notify_failure=not getattr(event,"_gateway_reply_delivered",False))
        else:
            state=await self._finish_turn(event,True)
        if state is not None:event.metadata["squire_recorded_outcome"]=state
        if self._completion and self._completion[0]==event_id:self._completion[1].set()

    async def _notify_turn_error(self,event,error):
        if event.metadata.get("squire_event_id"):
            if (event.metadata.get("squire_recorded_outcome")=="uncertain"
                    and not getattr(event,"_gateway_reply_delivered",False)
                    and not event.metadata.get("squire_uncertainty_notified")):
                event.metadata["squire_uncertainty_notified"]=True
                await self.send(event.source.chat_id,self.uncertain_turn_notice)
            return None  # The terminal failure and safe reply were recorded atomically.
        return await super()._notify_turn_error(event,error)

    async def _outbox_loop(self):
        while self._running:
            try:
                self.store.mark_runtime(self.scope.generation,True,self._model_ready,self._owner_provider)
                await asyncio.to_thread(self.broker.flush,self.store)
            except sqlite3.OperationalError:
                log.warning("Squire durable storage unavailable during outbox flush")
                await asyncio.sleep(1)
            await asyncio.sleep(.5)

    async def _media_cleanup_loop(self):
        from .media import cleanup
        while self._running:
            await asyncio.to_thread(cleanup,self.scope)
            await asyncio.sleep(.5)

    async def _approvals_loop(self):
        while self._running:
            try:
                response=await asyncio.to_thread(self.broker.request,"GET","/v1/approvals")
                for approval in response.get("approvals",[]):
                    event={"event_id":"approval:"+approval["approval_id"],"conversation_id":self.scope.conversation_id,"tenant_id":self.scope.tenant_id,"runtime_id":self.scope.runtime_id,"chat_type":"dm","sender_id":"owner-approved-request","provider_message_id":approval["approval_id"],"timestamp":float(approval["expires_at"])-600,"payload":{"text":"The owner explicitly approved this group-requested private action. Perform only the approved action and report the result privately; do not share anything with the group. Approved request: "+approval["summary"],"expires_at":int(approval["expires_at"])}}
                    self.store.accept([event],self.scope)
            except Exception:pass  # Dependency unavailable: retain state, never invent approval.
            await asyncio.sleep(15)

    async def send(self,chat_id,content,reply_to=None,metadata=None,*,_media=None):
        if str(chat_id)!=self.scope.conversation_id:return SendResult(success=False,error="destination outside runtime scope",error_kind="forbidden")
        if isinstance(content,str) and not _media:
            content=plain(content)
            if content is None:return SendResult(success=True,message_id="hidden")
        if not content and not _media:return SendResult(success=True,message_id="empty")
        event=_current_event.get();event_id=event.metadata.get("squire_event_id") if event else None
        deadline=event.metadata.get("squire_expires_at",0) if event else None
        if expired(deadline):
            if event:event.metadata["squire_delivery_expired"]=True
            return SendResult(success=False,error="source message expired",error_kind="expired")
        if event_id:
            ordinal=self._send_counts.get(event_id,0);self._send_counts[event_id]=ordinal+1
            key="event:"+event_id+":"+str(ordinal)
        else:
            from .scheduled import response_key
            identity=str(content)+(":"+hashlib.sha256(_media["data_base64"].encode()).hexdigest() if _media else "")
            key=response_key(identity)
            if not key:
                operation=os.environ.get("SQUIRE_OUTBOUND_OPERATION_ID")
                if metadata and metadata.get("job_id"):
                    return SendResult(success=False,error="scheduled delivery identity missing",error_kind="invalid")
                if operation:
                    key="operation:"+hashlib.sha256((operation+":"+str(content)).encode()).hexdigest()
                else:
                    import uuid
                    key="adhoc:"+str(uuid.uuid4())
        payload={"conversation_id":self.scope.conversation_id,"response_key":key,"text":str(content)[:32000],"priority":"interactive" if event_id else "scheduled"}
        if event:payload["_expires_at"]=deadline
        if _media:payload["media"]=_media
        if event_id and not event_id.startswith("approval:"):payload["cause_event_id"]=event_id
        if event and event.metadata.get("squire_approval_id") and _final_send.get() and not _media:payload["_approval_id"]=event.metadata["squire_approval_id"]
        if reply_to and event:payload["reply_to"]=event.metadata.get("squire_provider_message_id",reply_to)
        self.store.enqueue(payload)
        # Interim sends include the gateway's "Working" heartbeat; agent commentary is tracked by on_interim_message.
        if not (metadata or {}).get("_interim_send"):self.last_heard=time.monotonic()
        return SendResult(success=True,message_id=key)

    async def _send_file(self,chat_id,path,kind,caption=None,reply_to=None,metadata=None,file_name=None):
        import base64
        import mimetypes
        from pathlib import Path
        safe=self.validate_media_delivery_path(str(path))
        if not safe:return SendResult(success=False,error="attachment path rejected",error_kind="invalid")
        file=Path(safe)
        try:
            if not file.is_file() or file.stat().st_size>10*1024*1024:return SendResult(success=False,error="attachment exceeds pilot size limit",error_kind="invalid")
            with file.open("rb") as stream:body=stream.read(10*1024*1024+1)
            if len(body)>10*1024*1024:return SendResult(success=False,error="attachment exceeds pilot size limit",error_kind="invalid")
        except OSError:return SendResult(success=False,error="attachment unavailable",error_kind="invalid")
        mime=mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        if kind=="audio" and file.suffix.lower()==".ogg":mime="audio/ogg"
        name=Path(file_name or file.name).name.replace("\\","_")[:160] or "attachment"
        media={"data_base64":base64.b64encode(body).decode(),"mime_type":mime,"filename":name,"media_type":kind,"ptt":kind=="audio" and mime=="audio/ogg"}
        return await self.send(chat_id,caption or "",reply_to,metadata,_media=media)

    async def send_image_file(self,chat_id,image_path,caption=None,reply_to=None,metadata=None,**kwargs):
        return await self._send_file(chat_id,image_path,"image",caption,reply_to,metadata)

    async def send_voice(self,chat_id,audio_path,caption=None,reply_to=None,metadata=None,**kwargs):
        return await self._send_file(chat_id,audio_path,"audio",caption,reply_to,metadata)

    async def send_video(self,chat_id,video_path,caption=None,reply_to=None,metadata=None,**kwargs):
        return await self._send_file(chat_id,video_path,"video",caption,reply_to,metadata)

    async def send_document(self,chat_id,file_path,caption=None,file_name=None,reply_to=None,metadata=None,**kwargs):
        return await self._send_file(chat_id,file_path,"document",caption,reply_to,metadata,file_name)

    async def send_final_ledgered(self,*args,**kwargs):
        token=_final_send.set(True)
        try:return await super().send_final_ledgered(*args,**kwargs)
        finally:_final_send.reset(token)

    async def get_chat_info(self,chat_id):
        if str(chat_id)!=self.scope.conversation_id:raise ValueError("destination outside runtime scope")
        return {"name":"Squire conversation","type":self.scope.kind}

    @staticmethod
    def extract_local_files(content):
        # Only deliberate sends (MEDIA: tags, send tools) attach files; a path mentioned in prose stays text.
        return [],content

    def toolsets_for_source(self,source):
        # Nonempty, explicit replacement; no empty-list -> all-tools fallback.
        return ["memory","squire-group"] if self.scope.kind=="group" else None


async def standalone_send(config,chat_id,message,*,thread_id=None,media_files=None,force_document=False):
    adapter=SquireAdapter(config)
    result=await adapter.send(chat_id,message)
    if not result.success:return {"error":result.error}
    from pathlib import Path
    for path,is_voice in media_files or []:
        suffix=Path(path).suffix.lower()
        kind="document" if force_document else "audio" if is_voice or suffix in {".ogg",".mp3",".m4a",".wav"} else "image" if suffix in {".jpg",".jpeg",".png",".webp",".gif"} else "video" if suffix in {".mp4",".mov",".webm"} else "document"
        result=await adapter._send_file(chat_id,path,kind)
        if not result.success:return {"error":result.error}
    await asyncio.to_thread(adapter.broker.flush,adapter.store)
    return {"success":True,"message_id":result.message_id}
