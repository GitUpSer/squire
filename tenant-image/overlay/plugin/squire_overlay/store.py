"""Commit-before-ack inbox and outbox; never repeat uncertain agent/tool execution."""
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

log=logging.getLogger(__name__)
_FAILURE_REASONS={"gateway_dispatch_failed","gateway_completion_missing","gateway_cancelled",
                  "gateway_delivery_expired","gateway_handler_failed","gateway_delivery_failed",
                  "gateway_executor_abandoned"}

class ScopeError(ValueError): pass
class QueueFull(RuntimeError): pass

def expired(deadline):
    return deadline is not None and time.time() >= deadline

class Store:
    def __init__(self,path):
        self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS inbox (
              sequence INTEGER PRIMARY KEY AUTOINCREMENT,
              event_id TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL,
              payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
              received REAL NOT NULL, started REAL, finished REAL, failure TEXT);
            CREATE TABLE IF NOT EXISTS outbox (
              response_key TEXT PRIMARY KEY, payload TEXT NOT NULL,
              state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
              next_attempt REAL NOT NULL DEFAULT 0, operation_id TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS tools (
              operation_id TEXT PRIMARY KEY,event_id TEXT NOT NULL,tool_name TEXT NOT NULL,
              argument_digest TEXT NOT NULL,state TEXT NOT NULL,started REAL NOT NULL,finished REAL);
            CREATE TABLE IF NOT EXISTS runtime (id INTEGER PRIMARY KEY CHECK(id=1),pid INTEGER,generation INTEGER,ready INTEGER,model_ready INTEGER,updated REAL);
            CREATE INDEX IF NOT EXISTS inbox_state_sequence ON inbox(state,sequence);
            CREATE INDEX IF NOT EXISTS tools_event_id ON tools(event_id);
            CREATE INDEX IF NOT EXISTS outbox_pending_created ON outbox(created) WHERE state='pending';
            ''')
            db.execute("BEGIN IMMEDIATE")
            if "owner_provider" not in {row[1] for row in db.execute("PRAGMA table_info(runtime)")}:
                db.execute("ALTER TABLE runtime ADD COLUMN owner_provider TEXT")
        os.chmod(self.path,0o600)

    @contextmanager
    def db(self):
        db=sqlite3.connect(self.path,timeout=20)
        db.row_factory=sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            yield db
            db.commit()
        except BaseException:
            db.rollback();raise
        finally: db.close()

    def accept(self,events,config):
        if not isinstance(events,list) or not 1<=len(events)<=20: raise ScopeError("invalid event batch")
        accepted=[]
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            pending=db.execute("SELECT COUNT(*) FROM inbox WHERE state IN ('pending','running','uncertain')").fetchone()[0]
            for event in events:
                allowed={"event_id","conversation_id","tenant_id","runtime_id","chat_type","sender_id","provider_message_id","timestamp","payload"}
                if not isinstance(event,dict) or set(event)!=allowed: raise ScopeError("invalid event shape")
                if (event["conversation_id"],event["tenant_id"],event["runtime_id"],event["chat_type"])!=(config.conversation_id,config.tenant_id,config.runtime_id,config.kind): raise ScopeError("event outside runtime scope")
                if any(not isinstance(event[key],str) or not 1<=len(event[key])<=200 for key in ("event_id","sender_id","provider_message_id")): raise ScopeError("invalid event identity")
                timestamp=event["timestamp"]
                if isinstance(timestamp,bool) or not isinstance(timestamp,(float,int)) or not math.isfinite(timestamp) or not 0<=timestamp<=253402300799:
                    raise ScopeError("invalid event timestamp")
                payload=event["payload"]
                if not isinstance(payload,dict) or "expires_at" not in payload or set(payload)-{"text","reply_to","mentions","media","expires_at"}: raise ScopeError("invalid event payload")
                deadline=payload["expires_at"]
                if deadline is not None and (type(deadline) is not int or not 1<=deadline<=253402300799):raise ScopeError("invalid event expiry")
                if not isinstance(payload.get("text",""),str) or len(payload.get("text",""))>32000: raise ScopeError("invalid text")
                if payload.get("reply_to") is not None and (not isinstance(payload["reply_to"],str) or len(payload["reply_to"])>200):raise ScopeError("invalid reply identity")
                if "mentions" in payload and (not isinstance(payload["mentions"],list) or len(payload["mentions"])>100 or any(not isinstance(item,str) or len(item)>200 for item in payload["mentions"])):raise ScopeError("invalid mentions")
                encoded=json.dumps(event,sort_keys=True,separators=(",",":"));fingerprint=hashlib.sha256(encoded.encode()).hexdigest()
                previous=db.execute("SELECT fingerprint FROM inbox WHERE event_id=?",(event["event_id"],)).fetchone()
                if previous:
                    if previous["fingerprint"]!=fingerprint: raise ScopeError("event identity reused with different payload")
                else:
                    if pending>=200: raise QueueFull("runtime inbox full")
                    db.execute("INSERT INTO inbox(event_id,fingerprint,payload,received) VALUES(?,?,?,?)",(event["event_id"],fingerprint,encoded,time.time()));pending+=1
                accepted.append(event["event_id"])
        return accepted

    def recover(self):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            counts={"pending":0,"running":0,"uncertain":0}
            failures={"process_interrupted":0,"execution_outcome_unknown":0,"other":0}
            failures.update(dict.fromkeys(sorted(_FAILURE_REASONS),0))
            for state,failure,count in db.execute("""SELECT state,failure,COUNT(*) FROM inbox
                WHERE state IN ('pending','running','uncertain') GROUP BY state,failure"""):
                counts[state]+=count
                if failure:failures[failure if failure in failures else "other"]+=count
            rows=db.execute("SELECT event_id FROM inbox WHERE state='running'").fetchall()
            db.execute("UPDATE inbox SET state='uncertain',failure='process_interrupted' WHERE state='running'")
            db.execute("UPDATE tools SET state='uncertain' WHERE state='running'")
        report=log.warning if counts["pending"] or counts["running"] or counts["uncertain"] else log.info
        report("Squire inbox before recovery: pending=%d running=%d uncertain=%d failure_counts=%s",
                 counts["pending"],counts["running"],counts["uncertain"],failures)
        return [row[0] for row in rows]

    def claim(self):
        notice=None
        with self.db() as db:
            # Most polls have no work. A new arrival after this read is picked
            # up next poll. All decisions to claim or notify still take the lock.
            if not db.execute("SELECT 1 FROM inbox WHERE state IN ('pending','uncertain') LIMIT 1").fetchone():
                return None
            db.execute("BEGIN IMMEDIATE")
            # One uncertain operation blocks later execution until explicit reconciliation.
            if db.execute("SELECT 1 FROM inbox WHERE state='uncertain' LIMIT 1").fetchone():
                notice=self._queue_status_notice(db,"uncertain")
            elif not db.execute("SELECT 1 FROM inbox WHERE state='running' LIMIT 1").fetchone():
                row=db.execute("SELECT event_id,payload FROM inbox WHERE state='pending' ORDER BY sequence LIMIT 1").fetchone()
                if not row:return None
                event=self._decode_event(row)
                if event is None:
                    db.execute("UPDATE inbox SET state='cancelled',finished=?,failure='invalid_stored_event' WHERE event_id=?",(time.time(),row[0]))
                    return None
                db.execute("UPDATE inbox SET state='running',started=? WHERE event_id=?",(time.time(),row[0]))
                return event
        if notice:log.warning("Squire queued inbox status notice: kind=%s count=1",notice)
        return None

    @staticmethod
    def _decode_event(row):
        try:event=json.loads(row["payload"])
        except (ValueError,TypeError):return None
        if not isinstance(event,dict) or event.get("event_id")!=row["event_id"] or not isinstance(event.get("payload"),dict):return None
        return event

    def notify_waiting(self,event_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT failure FROM inbox WHERE event_id=? AND state='running'",(event_id,)).fetchone()
            if row is None:return
            if row["failure"]!="gateway_waiting":
                db.execute("UPDATE inbox SET failure='gateway_waiting' WHERE event_id=?",(event_id,))
            notice=self._queue_status_notice(db,"running")
        if notice:log.warning("Squire queued inbox status notice: kind=%s count=1",notice)

    def _queue_status_notice(self,db,state):
        # Use the latest unexpired customer message so an old blocker or a
        # previously reported interruption cannot leave new arrivals silent.
        rows=db.execute("""SELECT event_id,payload,state FROM inbox
            WHERE state IN ('pending',?) AND event_id NOT LIKE 'approval:%'
            ORDER BY state='pending' DESC,sequence DESC""",(state,))
        for row in rows:
            if state=="running":
                kind="waiting"
                text="A task is taking longer than expected, so I’m holding any queued messages until it finishes."
            else:
                kind="blocked" if row["state"]=="pending" else "recovery"
                text="An earlier task may have taken an action before it was interrupted. I’ve paused queued work until the pilot operator can review that task."
            inserted=self._queue_event_notice(db,row,kind,text)
            if inserted is not None:return kind if inserted else None

    def _queue_event_notice(self,db,row,kind,text):
        event=self._decode_event(row)
        if event is None or not isinstance(event.get("conversation_id"),str):return None
        deadline=event["payload"].get("expires_at",0)
        if (deadline is not None and type(deadline) is not int) or expired(deadline):return None
        event_id=row["event_id"]
        key=kind+":"+event_id
        if len(key)>200:key=kind+":"+hashlib.sha256(event_id.encode()).hexdigest()
        payload={"conversation_id":event["conversation_id"],"response_key":key,"text":text,
            "priority":"interactive","cause_event_id":event_id,"_expires_at":deadline}
        # Older releases could queue the recovery key with different text.
        return bool(db.execute("INSERT OR IGNORE INTO outbox(response_key,payload,created) VALUES(?,?,?)",
            (key,json.dumps(payload,sort_keys=True,separators=(",",":")),time.time())).rowcount)

    def claim_control(self,predicate):
        """Owner control replies may resolve an approval while its turn is waiting."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT event_id,payload FROM inbox WHERE state='pending' ORDER BY sequence"):
                event=self._decode_event(row)
                if event is not None and predicate(event):
                    db.execute("UPDATE inbox SET state='running',started=? WHERE event_id=?",(time.time(),row[0]))
                    return event
        return None

    def has_pending(self):
        with self.db() as db:return db.execute("SELECT 1 FROM inbox WHERE state='pending' LIMIT 1").fetchone() is not None

    def cancel(self,event_id):
        with self.db() as db:db.execute("UPDATE inbox SET state='cancelled',finished=? WHERE event_id=?",(time.time(),event_id))

    def event_expiry(self,event_id):
        with self.db() as db:
            row=db.execute("SELECT payload FROM inbox WHERE event_id=?",(event_id,)).fetchone()
            return json.loads(row[0])["payload"].get("expires_at",0) if row else 0

    def defer(self,event_id):
        with self.db() as db:db.execute("UPDATE inbox SET state='pending',started=NULL,failure=NULL WHERE event_id=? AND state='running'",(event_id,))

    def finish(self,event_id,success,*,cancelled=False,terminal_failure=False,reason=None,notify_failure=True):
        """Fence unknown work. Only a confirmed terminal outcome with no tool record can skip review."""
        notice=False
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state,failure=("done",None) if success else ("uncertain","execution_outcome_unknown")
            if not success and (cancelled or terminal_failure) and not db.execute(
                "SELECT 1 FROM tools WHERE event_id=? LIMIT 1",(event_id,)
            ).fetchone():
                state,failure=("cancelled",None) if cancelled else ("failed","terminal_turn_failure")
            if failure and reason in _FAILURE_REASONS:failure=reason
            changed=db.execute("UPDATE inbox SET state=?,finished=?,failure=? WHERE event_id=? AND state='running'",
                (state,time.time(),failure,event_id)).rowcount
            if not changed:return None
            if state=="failed" and notify_failure and not event_id.startswith("approval:"):
                # Record the notice in the same transaction as the turn outcome.
                row=db.execute("SELECT event_id,payload FROM inbox WHERE event_id=?",(event_id,)).fetchone()
                notice=self._queue_event_notice(db,row,"failed","I couldn’t complete that request. I’ll continue with any other messages you’ve sent.")
        if state in {"failed","uncertain"}:
            event_ref=hashlib.sha256(event_id.encode()).hexdigest()[:16]
            log.warning("Squire turn %s: event_ref=%s reason=%s notice_queued=%s",state,event_ref,failure,bool(notice))
        return state

    def resolve(self,event_id):
        with self.db() as db:
            return db.execute("UPDATE inbox SET state='reconciled',finished=? WHERE event_id=? AND state='uncertain'",(time.time(),event_id)).rowcount==1

    def enqueue(self,payload):
        key=payload["response_key"];encoded=json.dumps(payload,sort_keys=True,separators=(",",":"))
        with self.db() as db:
            previous=db.execute("SELECT payload FROM outbox WHERE response_key=?",(key,)).fetchone()
            if previous and previous[0]!=encoded: raise ScopeError("response key reused")
            db.execute("INSERT OR IGNORE INTO outbox(response_key,payload,created) VALUES(?,?,?)",(key,encoded,time.time()))
        return key

    def outbox(self):
        with self.db() as db:
            row=db.execute("SELECT * FROM outbox WHERE state='pending' AND next_attempt<=? ORDER BY created LIMIT 1",(time.time(),)).fetchone()
            return dict(row) if row else None

    def outbox_result(self,key,operation_id=None,terminal=False):
        with self.db() as db:
            db.execute("UPDATE outbox SET state=?,operation_id=?,attempts=attempts+1,next_attempt=? WHERE response_key=?",("accepted" if operation_id else "cancelled" if terminal else "pending",operation_id,time.time()+10,key))

    def status(self,generation):
        with self.db() as db:
            row=db.execute("SELECT * FROM runtime WHERE id=1").fetchone()
            uncertain,stalled=db.execute("""SELECT COUNT(CASE WHEN state='uncertain' THEN 1 END),
                COUNT(CASE WHEN state='running' AND failure='gateway_waiting' THEN 1 END) FROM inbox
                WHERE state IN ('uncertain','running')""").fetchone()
            alive=False
            if row and row["generation"]==generation:
                try: os.kill(row["pid"],0);alive=True
                except (ProcessLookupError,PermissionError): pass
            ready=bool(alive and row["ready"] and row["model_ready"])
            owner=row["owner_provider"] if ready and 0<=time.time()-row["updated"]<=60 else None
            return {"ready":bool(alive and row["ready"]),"model_ready":ready,"deployment_generation":generation,
                    "uncertain":uncertain,"stalled":stalled,"owner_provider":owner}

    def mark_runtime(self,generation,ready,model_ready,owner_provider=None):
        if owner_provider not in {None,"anthropic","openai","chatgpt"}:raise ValueError("invalid owner provider")
        with self.db() as db: db.execute("INSERT OR REPLACE INTO runtime(id,pid,generation,ready,model_ready,updated,owner_provider) VALUES(1,?,?,?,?,?,?)",(os.getpid(),generation,int(ready),int(model_ready),time.time(),owner_provider))

    def execution_allowed(self,event_id,*,require_head=False):
        with self.db() as db:
            return db.execute("""SELECT 1 FROM inbox AS claimed WHERE event_id=? AND state='running'
                AND (NOT ? OR NOT EXISTS (SELECT 1 FROM inbox AS blocker
                    WHERE blocker.state='uncertain'
                        OR (blocker.state='running' AND blocker.sequence<claimed.sequence)))""",
                (event_id,require_head)).fetchone() is not None

    def tool_start(self,tool_name,args,call_id,*,event_id):
        digest=hashlib.sha256(json.dumps(args,sort_keys=True,default=str).encode()).hexdigest()
        operation=hashlib.sha256((event_id+":"+str(call_id)+":"+tool_name+":"+digest).encode()).hexdigest()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # A real tool start and a no-tool completion cannot both win.
            if not db.execute("SELECT 1 FROM inbox WHERE event_id=? AND state='running'",(event_id,)).fetchone():return False
            prior=db.execute("SELECT state FROM tools WHERE operation_id=?",(operation,)).fetchone()
            if prior:return False
            db.execute("INSERT INTO tools VALUES(?,?,?,?,?,?,NULL)",(operation,event_id,tool_name,digest,"running",time.time()))
        return operation

    def tool_finish(self,tool_name,args,call_id,*,event_id):
        digest=hashlib.sha256(json.dumps(args,sort_keys=True,default=str).encode()).hexdigest()
        operation=hashlib.sha256((event_id+":"+str(call_id)+":"+tool_name+":"+digest).encode()).hexdigest()
        with self.db() as db:db.execute("UPDATE tools SET state='done',finished=? WHERE operation_id=?",(time.time(),operation))
