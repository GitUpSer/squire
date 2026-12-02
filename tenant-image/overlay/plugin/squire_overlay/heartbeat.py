"""Minimal pilot readiness: same storage/adapter boundary the broker relies on."""
import json
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from .config import RuntimeConfig
from .store import Store

QUEUE_HEADER="X-Squire-Pilot-Queue"
MAX_QUEUE_COUNT=200


def reconcile_provider(scope,status):
    if scope.kind!="dm" or not status.get("owner_provider"):return True
    import squire_connect
    connection=squire_connect.connection_status(str(scope.home))
    provider=status["owner_provider"]
    # An old same-provider process is not proof that a new credential was adopted.
    if connection.get("state") not in {"none","connected"}:return True
    if connection.get("state")=="connected" and connection.get("provider")!=provider:return True
    return squire_connect.notify_control_api(provider)


def run(once=False):
    scope=RuntimeConfig.from_env();store=Store(scope.database);stop=threading.Event()
    def emit(status,queue=None):
        payload={key:status[key] for key in ("ready","model_ready","deployment_generation")}
        headers={"Authorization":"Bearer "+scope.control_token,"Content-Type":"application/json"}
        if queue is not None:
            headers[QUEUE_HEADER]=f"{queue[0]},{queue[1]}"
        request=urllib.request.Request(scope.control_url+"/v1/runtime/"+scope.runtime_id+"/heartbeat",method="POST",data=json.dumps(payload).encode(),headers=headers)
        try:
            with urllib.request.urlopen(request,timeout=15) as response:return 200<=response.status<300
        except (OSError,urllib.error.URLError):return False
    if once:
        status=store.status(scope.generation)
        return 0 if emit(status) and reconcile_provider(scope,status) else 1
    signal.signal(signal.SIGTERM,lambda *_:stop.set());signal.signal(signal.SIGINT,lambda *_:stop.set())
    previous=None;previous_queue=None;last_sent=0;last_queue_sent=0
    interval=max(30,int(os.environ.get("SQUIRE_HEARTBEAT_INTERVAL","1800")))
    while not stop.wait(2):
        status=store.status(scope.generation)
        snapshot=(status["ready"],status["model_ready"])
        queue=(min(status["uncertain"],MAX_QUEUE_COUNT),min(status["stalled"],MAX_QUEUE_COUNT))
        # A header keeps the readiness body compatible with earlier control APIs.
        now=time.monotonic()
        report_queue=queue!=previous_queue or any(queue) and now-last_queue_sent>=interval
        if snapshot!=previous or report_queue or now-last_sent>=interval:
            if emit(status,queue if report_queue else None):
                previous_queue=queue
                if report_queue:last_queue_sent=time.monotonic()
                if reconcile_provider(scope,status):previous=snapshot;last_sent=time.monotonic()
    return 0
