import sqlite3
from pathlib import Path

import httpx
import pytest
from sqlmodel import Session, select

from conftest import headers
from messaging.db import engine
from messaging.models import InboxEvent, Outbox
from messaging.schemas import Event
from messaging.service import now
from messaging.worker import claim_outbound, send
from test_messaging import enable, event, imported, ingest, runtime


@pytest.mark.parametrize("unavailable", [
    None, "other binding", "old generation", "uncertain", "original expired",
    "reply expired", "purged", "deleted", "native expired", "native deadline reached while reading",
    "native current", "other binding native expiry",
])
def test_reply_context_uses_only_available_text_sent_to_this_chat(client, monkeypatch, unavailable):
    binding = imported()
    runtime(binding)
    group = imported(phone="120333444@g.us", kind="group", owner="15550000001@s.whatsapp.net")
    runtime(group, kind="group", token="g" * 40)
    outbound_headers = headers("dm")
    if unavailable == "other binding":
        binding, outbound_headers = group, headers("group")
    answer = "Choose one:\n1. First option\n2. Second option"
    outbound = client.post("/v1/outbound", headers=outbound_headers, json={
        "conversation_id": binding, "response_key": "answer", "text": answer,
    })
    assert outbound.status_code == 200
    ingest([event(text="the second one", reply_to="agent-answer")])
    with Session(engine()) as db:
        incoming = db.exec(select(InboxEvent)).one()
        original = db.get(Outbox, outbound.json()["operation_id"])
        original.provider_message_id = "agent-answer"
        original.state = "accepted"
        original.completed_at = now()
        if unavailable == "old generation":
            original.binding_generation -= 1
        elif unavailable == "uncertain":
            original.state = "uncertain"
        elif unavailable == "original expired":
            original.expires_at = now() - 1
        elif unavailable == "reply expired":
            incoming.expires_at = int(now()) - 1
        elif unavailable == "purged":
            original.payload_enc = None
        db.add(original)
        db.add(incoming)
        path = f"/v1/reply-context/{incoming.id}"
        db.commit()
    if unavailable == "deleted":
        ingest([event(sequence=2, kind="delete", from_me=True, provider_message_id="agent-answer")],
               before="1", after="2")
    if unavailable in {"native expired", "native deadline reached while reading",
                       "native current", "other binding native expiry"}:
        from messaging import quotes

        deadline = int(now()) + 60
        mirror_scope = {"chat": "120333444@g.us", "chat_type": "group"} if (
            unavailable == "other binding native expiry") else {}
        ingest([event(sequence=2, from_me=True, provider_message_id="agent-answer",
                      expires_at=deadline, **mirror_scope)], before="1", after="2")
        with Session(engine()) as db:
            mirror = db.exec(select(InboxEvent).where(InboxEvent.provider_message_id == "agent-answer")).one()
            assert mirror.state == "ignored" and mirror.expires_at == deadline
        if unavailable != "native current":
            clock = iter([deadline - 1]) if unavailable == "native deadline reached while reading" else iter([])
            monkeypatch.setattr(quotes, "now", lambda: next(clock, deadline))
    response = client.get(path, headers=headers("dm"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"text": answer if unavailable in {None, "native current", "other binding native expiry"} else None}
    assert client.get(path, headers=headers("control")).status_code == 401
    assert client.get(path, headers=headers("group")).json() == {"text": None}


@pytest.mark.parametrize("mirror_state", ["current", "unknown", "expired", "revoked"])
def test_quote_context_after_transport_mirrors_outbound_send(client, monkeypatch, mirror_state):
    transport = Path(__file__).resolve().parents[2] / "whatsapp-transport" / "src"
    monkeypatch.syspath_prepend(str(transport))
    from whatsapp_transport.normalize import change_event, expiry_metadata

    chat = "15550000001@s.whatsapp.net"
    sent_id = "synthetic-sent-id"
    answer = "Choose one:\n1. First option\n2. Second option"
    scope = imported(phone=chat)
    runtime(scope)
    enable()
    queued = client.post("/v1/outbound", headers=headers("dm"), json={
        "conversation_id": scope, "response_key": "answer", "text": answer,
    })
    assert queued.status_code == 200

    def provider(request):
        if request.url.path.endswith("/entitlement"):
            return httpx.Response(200, json={"runtime_ready": True, "allowed": True})
        assert request.url.path == "/v1/send"
        return httpx.Response(200, json={"status": "accepted", "provider_message_id": sent_id})

    with httpx.Client(transport=httpx.MockTransport(provider)) as broker:
        send(claim_outbound(), broker)

    timestamp = int(now())
    activation = timestamp - 60
    with sqlite3.connect(":memory:") as store:
        store.execute("CREATE TABLE squire_message_expiry(chat_jid,msg_id,known,expires_at)")
        store.execute("INSERT INTO squire_message_expiry VALUES (?,?,?,?)", (
            chat, sent_id, int(mirror_state != "unknown"),
            timestamp - 1 if mirror_state == "expired" else None,
        ))
        known, deadline = expiry_metadata(store, chat, sent_id)
    sent_change = {"sequence": 1, "chat_jid": chat, "msg_id": sent_id,
                   "operation": "upsert", "message_time": timestamp}
    sent_message = {"ChatJID": chat, "FromMe": True, "Text": answer, "Timestamp": timestamp}
    mirrored = change_event("store", sent_change, sent_message, activation,
                            expiry_known=known, expires_at=deadline)
    assert mirrored["kind"] == ("message" if mirror_state in {"current", "revoked"} else "delete")
    changes = [mirrored]
    if mirror_state == "revoked":
        changes.append(change_event("store", {**sent_change, "sequence": 2, "operation": "delete"},
                                    None, activation))

    reply_id = "synthetic-quote-id"
    reply_change = {**sent_change, "sequence": len(changes) + 1, "msg_id": reply_id}
    changes.append(change_event("store", reply_change, {
        "ChatJID": chat, "SenderJID": chat, "FromMe": False, "Text": "the second one",
        "Timestamp": timestamp, "quoted_msg_id": sent_id,
    }, activation, verified_live=True, expiry_known=True))
    ingest([Event.model_validate(change) for change in changes], after=str(len(changes)))

    with Session(engine()) as db:
        outbound = db.get(Outbox, queued.json()["operation_id"])
        assert outbound.state == "accepted" and outbound.provider_message_id == sent_id
        reply = db.exec(select(InboxEvent).where(InboxEvent.provider_message_id == reply_id)).one()
        reply_path = "/v1/reply-context/" + reply.id
    result = client.get(reply_path, headers=headers("dm"))
    assert result.status_code == 200
    assert result.json() == {"text": answer if mirror_state == "current" else None}
