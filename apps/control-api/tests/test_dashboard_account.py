"""Permanent account sessions and locally stored owner dashboard data."""
from datetime import timedelta
from unittest.mock import Mock

from sqlmodel import Session

from control_api.config import get_settings
from control_api.db import get_engine
from control_api.models import Tenant, TenantStatus, utcnow
from control_api.pilot_models import PilotAccount, PilotAdmission, PilotEntitlement, PilotRuntime
from test_pilot import account_client, invitation, pilot, profile


def test_dashboard_survives_provisioning_expiry_and_closed_pilot(pilot, monkeypatch):
    with Session(get_engine()) as session:
        session.add(Tenant(id="owner-tenant", email="owner@example.com"))
        session.add(PilotAccount(id="owner", email="owner@example.com", tenant_id="owner-tenant"))
        session.add(PilotEntitlement(tenant_id="owner-tenant"))
        session.add(PilotRuntime(id="owner-tenant", owner_tenant_id="owner-tenant", scope_id="owner-scope"))
        session.commit()

    sent = Mock()
    messaging = Mock(side_effect=AssertionError("account overview must not depend on messaging"))
    monkeypatch.setattr("control_api.routers.pilot.send_auth_email", sent)
    monkeypatch.setattr("control_api.routers.pilot.MessagingClient.request", messaging)
    monkeypatch.setenv("PILOT_ADMISSION_OPEN", "false")
    get_settings.cache_clear()

    start = pilot.post("/v1/auth/start", json={"email": "owner@example.com"})
    assert start.status_code == 200
    verified = pilot.post("/v1/auth/verify", json={
        "code": sent.call_args.args[1],
        "challenge_id": start.json()["challenge_id"],
    })
    assert verified.status_code == 200
    assert "SameSite=strict" in verified.headers["set-cookie"]
    response = pilot.get("/v1/account")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    overview = response.json()
    assert overview["csrf_token"] == verified.json()["csrf_token"]
    assert overview["tenant_id"] == "owner-tenant"
    assert overview["setup_state"] == "setup_pending"
    assert overview["pilot_admission_open"] is False
    assert "messaging" not in overview
    pilot.headers["x-csrf-token"] = overview["csrf_token"]
    assert pilot.post("/v1/trial", json=profile("unused")).status_code == 503

    with Session(get_engine()) as session:
        ent = session.get(PilotEntitlement, "owner-tenant")
        ent.state = "active"
        ent.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()

    monkeypatch.setenv("PILOT_ENABLED", "false")
    get_settings.cache_clear()
    assert pilot.get("/v1/account").json()["trial_state"] == "expired"
    assert pilot.get("/v1/me").status_code == 503
    assert pilot.post("/v1/trial/extension", json={}).status_code == 503
    assert pilot.post("/v1/auth/logout", json={}, headers={"x-csrf-token": "invalid"}).status_code == 403
    assert pilot.post("/v1/auth/logout", json={}).status_code == 200
    assert pilot.get("/v1/account").status_code == 401

    start = pilot.post("/v1/auth/start", json={"email": "owner@example.com"})
    assert pilot.post("/v1/auth/verify", json={
        "code": sent.call_args.args[1],
        "challenge_id": start.json()["challenge_id"],
    }).status_code == 200
    assert pilot.get("/v1/account").json()["tenant_id"] == "owner-tenant"
    messaging.assert_not_called()


def test_overview_uses_only_session_owner_mapping(pilot):
    account_id = account_client(pilot)
    owner_token = pilot.cookies.get("squire_session")
    with Session(get_engine()) as session:
        session.add(Tenant(
            id="legacy-tenant", email="legacy@example.com",
            status=TenantStatus.SLEEPING, dek_set=True, internal_url="http://legacy.railway.internal:8080",
        ))
        session.get(PilotAccount, account_id).tenant_id = "legacy-tenant"
        session.commit()

    account_client(pilot, "other@example.com")
    overview = pilot.get("/v1/account", params={"tenant_id": "legacy-tenant"}).json()
    assert overview["email"] == "other@example.com"
    assert overview["tenant_id"] is None
    assert overview["setup_state"] == "unlinked"

    pilot.cookies.set("squire_session", owner_token)
    overview = pilot.get("/v1/account").json()
    assert overview["tenant_id"] == "legacy-tenant"
    assert overview["setup_state"] == "ready"
    assert overview["trial_state"] is None
    assert "internal_url" not in overview

    for status in (TenantStatus.STOPPED, TenantStatus.DELETED):
        with Session(get_engine()) as session:
            session.get(Tenant, "legacy-tenant").status = status
            session.commit()
        assert pilot.get("/v1/account").json()["setup_state"] == "unavailable"


def test_new_pilot_customer_requires_invitation_and_enabled_pilot(pilot, monkeypatch):
    token = invitation("invitee@example.com")
    sent = Mock()
    monkeypatch.setattr("control_api.routers.pilot.send_auth_email", sent)
    assert pilot.post("/v1/auth/start", json={"email": "invitee@example.com"}).status_code == 200
    sent.assert_not_called()

    monkeypatch.setenv("PILOT_ENABLED", "false")
    get_settings.cache_clear()
    response = pilot.post("/v1/auth/start", json={"email": "invitee@example.com", "invitation": token})
    assert response.status_code == 200
    sent.assert_not_called()


def test_dashboard_reports_expired_reservation(pilot, monkeypatch):
    account_id = account_client(pilot)
    tenant_id = pilot.post("/v1/trial", json=profile(invitation(account_id))).json()["tenant_id"]
    with Session(get_engine()) as session:
        session.get(PilotAdmission, account_id).reserved_until = utcnow() - timedelta(seconds=1)
        session.commit()

    monkeypatch.setattr("control_api.routers.pilot.MessagingClient.request", Mock(return_value={}))
    overview = pilot.get("/v1/account").json()
    assert overview["tenant_id"] == tenant_id
    assert overview["admission_state"] == "reservation_expired"
    assert pilot.get("/v1/me").json()["admission_state"] == "reserved"
