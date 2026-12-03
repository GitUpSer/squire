import pytest
from sqlmodel import Session, select
from conftest import headers
from messaging.db import engine
from messaging.groups import handle_command
from messaging.models import Binding, ControlCommand, GroupClaim, TenantState
from messaging.schemas import GroupSnapshot
from messaging.service import now
from test_messaging import event, imported

OWNER = "15550000001@s.whatsapp.net"
GROUP = "120333444@g.us"
PATH = "/v1/control/groups/claims"
REQUEST = {"tenant_id": "owner", "operation_id": "renew-group-operation"}


@pytest.fixture
def expired_claim(client):
    imported()
    response = client.post(PATH, headers=headers("control"), json=REQUEST)
    assert response.status_code == 200
    claim = response.json()
    with Session(engine()) as db:
        row = db.get(GroupClaim, claim["claim_id"])
        row.expires_at = now() - 1
        db.add(row)
        tenant = db.get(TenantState, "owner")
        tenant.group_limit = 1
        db.add(tenant)
        db.commit()
    return client.post(PATH, headers=headers("control"), json=REQUEST).json()


@pytest.mark.parametrize("target", [GROUP, "120999999@g.us"])
def test_explicit_renewal_preserves_import_and_requires_genuine_admin_claim(client, expired_claim, target):
    group = {"tenant_id": "owner", "account_id": "account-owner", "operation_id": "import-reviewed-group",
             "recipient": GROUP, "kind": "group", "owner_recipient": OWNER,
             "activated_at": 1000, "group_mode": "all"}
    imported_group = client.post("/v1/operator/bindings/import", headers=headers("operator"), json=group)
    assert imported_group.status_code == 200
    binding = imported_group.json()["conversation_id"]
    with Session(engine()) as db:
        original = db.get(Binding, binding).model_dump()
    # Default retries are stable, including after expiry; new claims still respect capacity.
    assert client.post(PATH, headers=headers("control"), json=REQUEST).json() == expired_claim
    assert client.post(PATH, headers=headers("control"), json={**REQUEST, "operation_id": "another-operation"}).status_code == 409
    response = client.post(PATH, headers=headers("control"), json={**REQUEST, "renew_expired": True})
    assert response.status_code == 200
    renewed = response.json()
    assert renewed["claim_id"] == expired_claim["claim_id"] and renewed["nonce"] != expired_claim["nonce"]
    assert renewed["expires_at"] > now() and renewed["state"] == "pending"
    assert client.post(PATH, headers=headers("control"), json={**REQUEST, "renew_expired": True}).status_code == 409
    # A lost renewal response is recoverable without rotating again.
    assert client.post(PATH, headers=headers("control"), json=REQUEST).json() == renewed
    with Session(engine()) as db:
        assert db.get(Binding, binding).model_dump() == original
        assert len(db.exec(select(GroupClaim)).all()) == 1
        snapshot = GroupSnapshot(jid=target, fetched_at=now(), participants=[{"jid": OWNER, "admin": True}])
        for nonce, sender in [(expired_claim["nonce"], OWNER), (renewed["nonce"], "15550000003@s.whatsapp.net")]:
            assert handle_command(db, event(text="!squire claim " + nonce, chat=target, chat_type="group", sender_jid=sender), snapshot)
            assert db.get(GroupClaim, renewed["claim_id"]).state == "pending"
            assert db.exec(select(ControlCommand)).all() == []
        assert handle_command(db, event(text="!squire claim " + renewed["nonce"], chat=target, chat_type="group", sender_jid=OWNER), snapshot)
        claim = db.get(GroupClaim, renewed["claim_id"])
        assert claim.state == ("activated" if target == GROUP else "limit_reached")
        commands = db.exec(select(ControlCommand)).all()
        assert len(commands) == (1 if target == GROUP else 0)
        if commands:
            assert commands[0].claim_id == claim.id and commands[0].binding_id == binding
        row = db.get(Binding, binding)
        assert (row.activated_at, row.mode, row.generation) == (1000, "all", original["generation"])


@pytest.mark.parametrize("changes", [
    {"state": "activated"}, {"state": "awaiting_admin"}, {"state": "conflict"},
    {"expires_at": 253402300799}, {"group_hash": "scoped"}, {"group_enc": "scoped"},
    {"owner_hash": "scoped"}, {"administrator_hash": "scoped"}, {"binding_id": "scoped"},
])
def test_renewal_rejects_used_live_or_scoped_claim_without_changes(client, expired_claim, changes):
    with Session(engine()) as db:
        row = db.get(GroupClaim, expired_claim["claim_id"])
        for key, value in changes.items():
            setattr(row, key, value)
        db.add(row)
        db.commit()
        db.refresh(row)
        original = row.model_dump()
    assert client.post(PATH, headers=headers("control"), json={**REQUEST, "renew_expired": True}).status_code == 409
    with Session(engine()) as db:
        assert db.get(GroupClaim, expired_claim["claim_id"]).model_dump() == original


def test_renewal_requires_control_principal_and_existing_same_tenant_claim(client, expired_claim):
    with Session(engine()) as db:
        original = db.get(GroupClaim, expired_claim["claim_id"]).model_dump()
    for principal in ("operator", "transport"):
        assert client.post(PATH, headers=headers(principal), json={**REQUEST, "renew_expired": True}).status_code == 401
    imported("other", "15550000002@s.whatsapp.net")
    for change in ({"tenant_id": "other"}, {"operation_id": "missing-operation"}):
        assert client.post(PATH, headers=headers("control"), json={**REQUEST, **change, "renew_expired": True}).status_code == 409
    with Session(engine()) as db:
        assert db.get(GroupClaim, expired_claim["claim_id"]).model_dump() == original
        assert len(db.exec(select(GroupClaim)).all()) == 1
