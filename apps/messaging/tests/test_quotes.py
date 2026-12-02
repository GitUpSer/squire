import pytest
from sqlmodel import Session, select

from conftest import headers
from messaging.db import engine
from messaging.models import InboxEvent, Outbox
from messaging.service import now
from test_messaging import event, imported, ingest, runtime


@pytest.mark.parametrize("unavailable", [
    None, "other binding", "old generation", "uncertain", "original expired",
    "reply expired", "purged", "deleted",
])
def test_reply_context_uses_only_available_text_sent_to_this_chat(client, unavailable):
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
    response = client.get(path, headers=headers("dm"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"text": answer if unavailable is None else None}
    assert client.get(path, headers=headers("control")).status_code == 401
    assert client.get(path, headers=headers("group")).json() == {"text": None}
