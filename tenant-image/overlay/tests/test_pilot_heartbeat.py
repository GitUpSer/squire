import json
from contextlib import contextmanager
from types import SimpleNamespace

from squire_overlay import heartbeat
from squire_overlay.store import Store


def test_queue_change_and_clear_use_existing_heartbeat(scope,monkeypatch):
    store=Store(scope.database)
    store.mark_runtime(scope.generation,True,True)
    with store.db() as db:
        db.execute("INSERT INTO inbox(event_id,fingerprint,payload,state,received) VALUES('running','hash','{}','running',0)")

    def no_change():
        pass

    def mark_waiting():
        store.notify_waiting("running")

    def block():
        store.recover()

    def clear():
        assert store.resolve("running")

    polls=iter([no_change,mark_waiting,no_change,block,no_change,clear,no_change])

    def wait(_):
        poll=next(polls,None)
        if poll is None:return True
        poll()
        return False

    reports=[]

    @contextmanager
    def urlopen(request,timeout):
        reports.append((json.loads(request.data),request.headers.get("X-squire-pilot-queue")))
        yield SimpleNamespace(status=200)

    monkeypatch.setattr(heartbeat.threading,"Event",lambda:SimpleNamespace(wait=wait))
    monkeypatch.setattr(heartbeat.signal,"signal",lambda *_:None)
    monkeypatch.setattr(heartbeat.time,"monotonic",lambda:100)
    monkeypatch.setattr(heartbeat.urllib.request,"urlopen",urlopen)
    assert heartbeat.run()==0
    body={"ready":True,"model_ready":True,"deployment_generation":scope.generation}
    assert reports==[(body,"0,0"),(body,"0,1"),(body,"1,0"),(body,"0,0")]
