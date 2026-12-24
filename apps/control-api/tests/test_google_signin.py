"""Signing in to the dashboard with Google: who gets in, and who must not."""
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from sqlmodel import Session, select

from control_api.config import get_settings
from control_api.db import get_engine
from control_api.pilot_models import PilotAccount, PilotSession
from test_pilot import invitation, pilot

TOKEN = "https://oauth2.googleapis.com/token"


@pytest.fixture
def web(pilot, monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "squire-id")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "squire-secret")
    get_settings.cache_clear()
    with Session(get_engine()) as session:
        session.add(PilotAccount(id="owner", email="owner@gmail.com"))
        session.add(PilotAccount(id="work", email="me@acme.example"))
        session.add(PilotAccount(id="gone", email="gone@gmail.com", state="deleted"))
        session.commit()
    return pilot


def begin(client):
    url = urlsplit(client.post("/v1/auth/google/start", json={}).json()["authorize_url"])
    return url, {key: values[0] for key, values in parse_qs(url.query).items()}


def finish(client, state, **extra):
    return client.post("/v1/auth/google/complete", json={"code": "one-time", "state": state, **extra})


def google_says(**claims):
    claims = {"aud": "squire-id", "email": "owner@gmail.com", "email_verified": True, **claims}
    segment = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return respx.post(TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "ya29.UNUSED", "id_token": f"h.{segment}.s"}))


def sessions():
    with Session(get_engine()) as session:
        return [row.account_id for row in session.exec(select(PilotSession)).all()]


@respx.mock
def test_an_existing_owner_signs_in_with_one_round_trip(web):
    exchange = google_says(email="Owner@Gmail.com")
    url, query = begin(web)
    assert url.netloc == "accounts.google.com" and query["redirect_uri"] == "http://testserver/dashboard"
    assert query["scope"] == "openid email" and "access_type" not in query  # identity only, no lasting access
    done = finish(web, query["state"])
    assert done.status_code == 200 and done.json()["account_id"] == "owner"
    assert "SameSite=strict" in done.headers["set-cookie"] and "ya29" not in done.text
    assert web.get("/v1/account").json()["email"] == "owner@gmail.com"
    sent = parse_qs(exchange.calls.last.request.content.decode())
    assert query["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(sent["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
    assert finish(web, query["state"]).status_code == 400  # spent


@respx.mock
def test_only_the_browser_that_began_can_finish(web):
    exchange = google_says()
    state = begin(web)[1]["state"]
    assert finish(web, "another-state").status_code == 400
    assert finish(web, "é").status_code == 400
    web.headers["origin"] = "https://attacker.invalid"
    assert finish(web, state).status_code == 403 and web.post("/v1/auth/google/start", json={}).status_code == 403
    web.headers["origin"] = "http://testserver"
    web.cookies.clear()  # a link planted in someone else's browser
    assert finish(web, state).status_code == 400
    assert not exchange.called and sessions() == []


@respx.mock
@pytest.mark.parametrize("claims,status", [
    ({"email": "stranger@gmail.com"}, 403),
    ({"email": "gone@gmail.com"}, 403),
    ({"email": "me@acme.example"}, 409),  # Google does not manage this address: a code is needed
    ({"email_verified": False}, 409),
    ({"aud": "another-app"}, 409),
    ({"email": None}, 409),
])
def test_everyone_else_is_refused(web, claims, status):
    google_says(**claims)
    assert finish(web, begin(web)[1]["state"]).status_code == status
    assert sessions() == []


@respx.mock
def test_workspace_addresses_and_invited_newcomers_get_in(web):
    google_says(email="me@acme.example", hd="acme.example")
    assert finish(web, begin(web)[1]["state"]).json()["account_id"] == "work"
    google_says(email="new@gmail.com")
    token = invitation("new@gmail.com")
    assert finish(web, begin(web)[1]["state"]).status_code == 403
    assert finish(web, begin(web)[1]["state"], invitation=token).status_code == 200
    google_says(email="thief@gmail.com")  # someone else's invitation
    assert finish(web, begin(web)[1]["state"], invitation=token).status_code == 403


@respx.mock
def test_google_trouble_is_a_clear_message(web, monkeypatch):
    respx.post(TOKEN).mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    assert finish(web, begin(web)[1]["state"]).status_code == 409
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
    get_settings.cache_clear()
    assert web.post("/v1/auth/google/start", json={}).status_code == 503
