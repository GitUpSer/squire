"""Calendar/GitHub connections: sign-in binding, token handling and tenant isolation."""
import base64
import hashlib
import json
import logging
import re
import time
from datetime import timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text
from sqlmodel import Session, SQLModel, select

from control_api.clients.vault import vault_public_key
from control_api.config import get_settings
from control_api.db import get_engine
from control_api.models import Tenant, TenantStatus, utcnow
from control_api.pilot_models import PilotAccount, PilotOAuthAttempt
from control_api.pilot_security import issue_session, runtime_token
from control_api.routers.connections import mint_key
from test_pilot import account_client, pilot, runtime_state

SEED = bytes(range(32))
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GITHUB_TOKEN = "https://github.com/login/oauth/access_token"
EVENTS = "https://www.googleapis.com/auth/calendar.events"
LIST = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
ID_TOKEN = "header." + base64.urlsafe_b64encode(json.dumps({"email": "me@example.com"}).encode()).decode().rstrip("=") + ".signature"
GOOGLE_GRANT = {"access_token": "ya29.ACCESS-SECRET", "refresh_token": "1//REFRESH-SECRET", "expires_in": 3600,
                "scope": f"openid https://www.googleapis.com/auth/userinfo.email {EVENTS} {LIST}", "id_token": ID_TOKEN}


@pytest.fixture
def conn(pilot, monkeypatch):
    for key, value in {"GOOGLE_OAUTH_CLIENT_ID": "google-id", "GOOGLE_OAUTH_CLIENT_SECRET": "google-app-secret",
                       "GITHUB_APP_CLIENT_ID": "github-id", "GITHUB_APP_CLIENT_SECRET": "github-app-secret",
                       "GITHUB_APP_SLUG": "squire-test", "VAULT_SIGNING_KEY": base64.b64encode(SEED).decode()}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    return pilot


def owner(client, email="customer@example.com", tenant="tenant-a"):
    """Sign `client` in as an account that owns a ready private agent."""
    account_client(client, email)
    with Session(get_engine()) as session:
        runtime_state(session, tenant=tenant, runtime=tenant)
        row = session.get(Tenant, tenant)
        row.status, row.dek_set, row.internal_url = TenantStatus.RUNNING, True, f"http://{tenant}.railway.internal:8080"
        session.get(PilotAccount, email).tenant_id = tenant
        session.commit()


def vault(tenant="tenant-a"):
    return f"http://{tenant}.railway.internal:8081"


def verify_signature(request, runtime_id):
    """Rebuild the contract's signed bytes and check them against the public key alone."""
    headers = request.headers
    assert re.fullmatch(r"[0-9a-f]{32}", headers["x-squire-nonce"])
    assert abs(time.time() - int(headers["x-squire-timestamp"])) < 30
    signed = "\n".join(["squire-vault-v1", runtime_id, headers["x-squire-timestamp"], headers["x-squire-nonce"],
                        request.method, request.url.path, hashlib.sha256(request.content).hexdigest()])
    public = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
    public.verify(base64.b64decode(headers["x-squire-signature"]), signed.encode())  # raises InvalidSignature


def begin(client, provider="google_calendar", install=False):
    response = client.post(f"/v1/connections/{provider}/start", json={"install": install})
    assert response.status_code == 200, response.text
    url = urlsplit(response.json()["authorize_url"])
    return url, {key: values[0] for key, values in parse_qs(url.query).items()}


def finish(client, state, provider="google_calendar", code="provider-one-time-code"):
    return client.post(f"/v1/connections/{provider}/complete", json={"code": code, "state": state})


def test_start_requires_session_csrf_origin_and_a_ready_agent(conn):
    assert conn.post("/v1/connections/google_calendar/start", json={}).status_code == 401
    account_client(conn, "unlinked@example.com")
    assert conn.post("/v1/connections/google_calendar/start", json={}).status_code == 409
    owner(conn)
    assert conn.post("/v1/connections/google_calendar/start", json={}, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert conn.post("/v1/connections/google_calendar/start", json={}, headers={"origin": "https://attacker.invalid"}).status_code == 403
    assert conn.post("/v1/connections/dropbox/start", json={}).status_code == 422

    url, query = begin(conn)
    assert (url.scheme, url.netloc, url.path) == ("https", "accounts.google.com", "/o/oauth2/v2/auth")
    assert query["client_id"] == "google-id" and query["redirect_uri"] == "http://testserver/dashboard"
    assert (query["response_type"], query["access_type"], query["prompt"], query["include_granted_scopes"]) == ("code", "offline", "consent", "false")
    assert {EVENTS, LIST} <= set(query["scope"].split())
    assert query["code_challenge_method"] == "S256"
    with Session(get_engine()) as session:
        attempt = session.exec(select(PilotOAuthAttempt)).one()
        # Only a digest of the state is stored, and the challenge really is S256(verifier).
        assert query["state"] not in json.dumps(attempt.model_dump(), default=str)
        assert query["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(attempt.verifier.encode()).digest()).rstrip(b"=").decode()

    url, query = begin(conn, "github")
    assert (url.netloc, url.path) == ("github.com", "/login/oauth/authorize")
    assert query["client_id"] == "github-id" and "client_secret" not in query
    # A first GitHub connection begins at the app's install screen and still carries a state.
    url, query = begin(conn, "github", install=True)
    assert (url.netloc, url.path) == ("github.com", "/apps/squire-test/installations/new")
    assert set(query) == {"state"} and len(query["state"]) >= 32
    assert begin(conn, "google_calendar", install=True)[0].netloc == "accounts.google.com"
    # Without a configured app slug there is no install screen to send anyone to.
    get_settings().github_app_slug = ""
    assert begin(conn, "github", install=True)[0].path == "/login/oauth/authorize"
    get_settings().github_app_slug = "squire-test"


def test_unconfigured_provider_is_reported_not_started(conn, monkeypatch):
    owner(conn)
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
    get_settings.cache_clear()
    assert conn.post("/v1/connections/google_calendar/start", json={}).status_code == 503
    monkeypatch.setenv("VAULT_SIGNING_KEY", "")
    get_settings.cache_clear()
    assert conn.post("/v1/connections/github/start", json={}).status_code == 503
    listing = conn.get("/v1/connections").json()
    assert listing["available"] is False
    assert listing["providers"]["google_calendar"] == {"configured": False}
    assert listing["providers"]["github"] == {"configured": True, "install_url": "https://github.com/apps/squire-test/installations/new"}


@respx.mock
def test_state_is_single_use_expiring_and_bound_to_session_account_and_provider(conn):
    owner(conn)
    exchange = respx.post(GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json=GOOGLE_GRANT))
    github = respx.post(GITHUB_TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "unused"}))
    stored = respx.put(vault() + "/v1/connections/google_calendar").mock(return_value=httpx.Response(200, json={"ok": True}))

    assert finish(conn, "never-issued").status_code == 400

    state = begin(conn)[1]["state"]
    assert finish(conn, state, provider="github").status_code == 400  # another provider

    first_session = conn.cookies.get("squire_session"), conn.headers["x-csrf-token"]
    with Session(get_engine()) as session:
        token, csrf = issue_session(session, "customer@example.com")
    conn.cookies.set("squire_session", token)
    conn.headers["x-csrf-token"] = csrf
    assert finish(conn, state).status_code == 400  # same account, another browser session

    owner(conn, "other@example.com", "tenant-b")
    assert finish(conn, state).status_code == 400  # another account
    assert exchange.call_count == github.call_count == 0

    conn.cookies.set("squire_session", first_session[0])
    conn.headers["x-csrf-token"] = first_session[1]
    assert finish(conn, state).status_code == 200  # the rejected attempts above did not spend it
    assert finish(conn, state).status_code == 400  # single use
    assert exchange.call_count == stored.call_count == 1

    expired = begin(conn)[1]["state"]
    with Session(get_engine()) as session:
        for attempt in session.exec(select(PilotOAuthAttempt).where(PilotOAuthAttempt.consumed == False)).all():  # noqa: E712
            attempt.expires_at = utcnow() - timedelta(seconds=1)
        session.commit()
    assert finish(conn, expired).status_code == 400
    assert exchange.call_count == 1

    # A failed exchange still spends the state.
    failing = begin(conn)[1]["state"]
    exchange.mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    assert finish(conn, failing).status_code == 409
    exchange.mock(return_value=httpx.Response(200, json=GOOGLE_GRANT))
    assert finish(conn, failing).status_code == 400
    assert stored.call_count == 1


@respx.mock
def test_missing_calendar_scope_is_refused_and_nothing_reaches_the_vault(conn):
    owner(conn)
    respx.post(GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json={**GOOGLE_GRANT, "scope": f"openid {LIST}"}))
    stored = respx.route(host="tenant-a.railway.internal").mock(return_value=httpx.Response(200, json={"ok": True}))
    response = finish(conn, begin(conn)[1]["state"])
    assert response.status_code == 409
    assert "Calendar access was not granted" in response.json()["detail"]
    assert stored.call_count == 0


@respx.mock
def test_complete_delivers_signed_tokens_and_keeps_them_out_of_database_logs_and_browser(conn, caplog):
    caplog.set_level(logging.DEBUG)
    owner(conn)
    exchange = respx.post(GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json=GOOGLE_GRANT))
    stored = respx.put(vault() + "/v1/connections/google_calendar").mock(return_value=httpx.Response(200, json={"ok": True}))
    state = begin(conn)[1]["state"]
    response = finish(conn, state)
    assert response.status_code == 200 and response.json() == {"connected": True}

    sent = {key: values[0] for key, values in parse_qs(exchange.calls.last.request.content.decode()).items()}
    assert sent["client_secret"] == "google-app-secret" and sent["code"] == "provider-one-time-code"
    assert sent["grant_type"] == "authorization_code" and sent["redirect_uri"] == "http://testserver/dashboard"
    with Session(get_engine()) as session:
        attempt = session.exec(select(PilotOAuthAttempt)).one()
        assert sent["code_verifier"] == attempt.verifier and attempt.consumed

    request = stored.calls.last.request
    verify_signature(request, "tenant-a")
    delivered = json.loads(request.content)
    assert delivered["identity"] == "me@example.com"
    assert delivered["access_token"] == "ya29.ACCESS-SECRET" and delivered["refresh_token"] == "1//REFRESH-SECRET"
    assert EVENTS in delivered["scopes"] and abs(delivered["expires_at"] - time.time() - 3600) < 30
    assert set(delivered) == {"identity", "scopes", "access_token", "refresh_token", "expires_at"}

    # GitHub App user tokens: no scopes, identity from /user.
    respx.post(GITHUB_TOKEN).mock(return_value=httpx.Response(200, json={
        "access_token": "ghu_ACCESS-SECRET", "refresh_token": "ghr_REFRESH-SECRET", "expires_in": 28800, "scope": ""}))
    user = respx.get("https://api.github.com/user").mock(return_value=httpx.Response(200, json={"login": "octocat"}))
    github = respx.put(vault() + "/v1/connections/github").mock(return_value=httpx.Response(200, json={"ok": True}))
    assert finish(conn, begin(conn, "github")[1]["state"], provider="github").status_code == 200
    assert user.calls.last.request.headers["authorization"] == "Bearer ghu_ACCESS-SECRET"
    verify_signature(github.calls.last.request, "tenant-a")
    delivered = json.loads(github.calls.last.request.content)
    assert (delivered["identity"], delivered["scopes"], delivered["refresh_token"]) == ("octocat", [], "ghr_REFRESH-SECRET")

    with get_engine().connect() as connection:
        dump = "".join(str(connection.execute(text(f"SELECT * FROM {name}")).all()) for name in SQLModel.metadata.tables)
    assert "pilotoauthattempt" in SQLModel.metadata.tables and "tenant-a" in dump
    for secret in ("ACCESS-SECRET", "REFRESH-SECRET", "provider-one-time-code", ID_TOKEN, state, "app-secret"):
        assert secret not in dump
        assert secret not in caplog.text
        assert secret not in response.text


@respx.mock
def test_second_account_only_ever_reaches_its_own_vault(conn):
    owner(conn)
    owner(conn, "other@example.com", "tenant-b")  # conn is now signed in as the second account
    first = respx.route(host="tenant-a.railway.internal").mock(return_value=httpx.Response(200, json={"connections": [{"identity": "first"}]}))
    second = respx.route(host="tenant-b.railway.internal").mock(return_value=httpx.Response(200, json={"connections": [], "state": "done"}))
    policies = {"resources": ["primary"], "policies": {"calendar.create_event": {"primary": "ask"}}}

    assert conn.get("/v1/connections", params={"tenant_id": "tenant-a"}).json()["connections"] == []
    assert conn.post("/v1/connections/google_calendar/settings", json=policies).status_code == 200
    assert conn.post("/v1/connections/google_calendar/disconnect", json={}).status_code == 200
    assert conn.post("/v1/connections/approvals/approval-1", json={"decision": "approve"}).status_code == 200
    assert conn.post("/v1/connections/google_calendar/settings", json={**policies, "tenant_id": "tenant-a"}).status_code == 422

    assert first.call_count == 0 and second.call_count == 4
    assert [call.request.url.path for call in second.calls] == [
        "/v1/state", "/v1/connections/google_calendar/settings", "/v1/connections/google_calendar/disconnect", "/v1/approvals/approval-1"]
    for call in second.calls:
        verify_signature(call.request, "tenant-b")
        with pytest.raises(Exception):
            verify_signature(call.request, "tenant-a")  # a captured request is useless against another tenant
    assert json.loads(second.calls[1].request.content) == policies
    assert second.calls[2].request.content == b""


@respx.mock
def test_listing_passes_state_through_and_degrades_when_the_vault_is_down(conn):
    owner(conn)
    state = respx.get(vault() + "/v1/state").mock(return_value=httpx.Response(200, json={"connections": [], "approvals": [], "activity": []}))
    response = conn.get("/v1/connections")
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"connections": [], "approvals": [], "activity": [], "available": True, "providers": {
        "google_calendar": {"configured": True},
        "gmail": {"configured": True, "redirect_uri": "http://testserver/dashboard"},
        "github": {"configured": True, "install_url": "https://github.com/apps/squire-test/installations/new"}}}
    for failure in (httpx.ConnectError("down"), httpx.Response(500), httpx.Response(401), httpx.Response(200, text="not json")):
        state.mock(side_effect=failure) if isinstance(failure, Exception) else state.mock(return_value=failure, side_effect=None)
        response = conn.get("/v1/connections")
        assert response.status_code == 200 and response.json()["available"] is False
        assert "connections" not in response.json() and response.json()["providers"]["google_calendar"]["configured"]


@respx.mock
def test_settings_are_validated_before_they_reach_the_vault_and_vault_errors_pass_through(conn):
    owner(conn)
    route = respx.post(vault() + "/v1/connections/github/settings").mock(return_value=httpx.Response(422))
    for bad in ({"resources": ["a/b"], "policies": {"github.read": {"a/b": "always"}}}, {"resources": ["x" * 201], "policies": {}},
                {"resources": ["r"] * 501, "policies": {}}, {"resources": "a/b", "policies": {}}, {"resources": []}):
        assert conn.post("/v1/connections/github/settings", json=bad).status_code == 422
    assert route.call_count == 0
    assert conn.post("/v1/connections/github/settings", json={"resources": [], "policies": {"github.read": {"a/b": "auto"}}}).status_code == 422
    assert route.call_count == 1

    decide = respx.post(vault() + "/v1/approvals/gone").mock(return_value=httpx.Response(409))
    assert conn.post("/v1/connections/approvals/gone", json={"decision": "approve"}).status_code == 409
    assert conn.post("/v1/connections/approvals/gone", json={"decision": "release"}).status_code == 422
    assert conn.post("/v1/connections/approvals/bad.id", json={"decision": "deny"}).status_code == 422  # ids are signed into a path
    assert decide.call_count == 1


@respx.mock
def test_disconnect_revokes_at_the_provider_and_tolerates_revocation_failure(conn):
    owner(conn)
    respx.post(vault() + "/v1/connections/google_calendar/disconnect").mock(return_value=httpx.Response(200, json={"ok": True, "revoke_token": "1//REVOKE-ME"}))
    respx.post(vault() + "/v1/connections/github/disconnect").mock(return_value=httpx.Response(200, json={"ok": True, "revoke_token": "ghu_REVOKE-ME"}))
    google = respx.post("https://oauth2.googleapis.com/revoke").mock(return_value=httpx.Response(200))
    github = respx.delete("https://api.github.com/applications/github-id/grant").mock(return_value=httpx.Response(204))

    response = conn.post("/v1/connections/google_calendar/disconnect", json={})
    assert response.json() == {"disconnected": True, "provider_revoked": True}
    assert parse_qs(google.calls.last.request.content.decode()) == {"token": ["1//REVOKE-ME"]}
    assert "REVOKE-ME" not in str(google.calls.last.request.url)  # body, never the query string (URLs get logged)

    assert conn.post("/v1/connections/github/disconnect", json={}).json() == {"disconnected": True, "provider_revoked": True}
    request = github.calls.last.request
    assert json.loads(request.content) == {"access_token": "ghu_REVOKE-ME"}
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"github-id:github-app-secret").decode()

    google.mock(return_value=httpx.Response(400, json={"error": "invalid_token"}))
    github.mock(side_effect=httpx.ConnectError("down"))
    for provider in ("google_calendar", "github"):
        response = conn.post(f"/v1/connections/{provider}/disconnect", json={})
        assert response.status_code == 200 and response.json() == {"disconnected": True, "provider_revoked": False}
        assert "REVOKE-ME" not in response.text


@respx.mock
def test_refresh_needs_the_runtime_credential_is_dm_only_and_maps_a_dead_grant(conn, caplog):
    caplog.set_level(logging.DEBUG)
    with Session(get_engine()) as session:
        runtime_state(session)
        runtime_state(session, runtime="group-a", kind="group")
    google = respx.post(GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "ya29.NEW-ACCESS", "expires_in": 3599}))
    body = {"provider": "google_calendar", "refresh_token": "1//REFRESH-SECRET"}
    path = "/v1/runtime/tenant-a/oauth/refresh"
    dm = {"authorization": "Bearer " + runtime_token("tenant-a", "control")}

    assert conn.post(path, json=body).status_code == 401
    owner(conn, "browser@example.com", "tenant-c")  # a signed-in customer is not a runtime
    assert conn.post(path, json=body).status_code == 401
    assert conn.post(path, json=body, headers={"authorization": "Bearer " + runtime_token("tenant-a", "egress")}).status_code == 403
    assert conn.post(path, json=body, headers={"authorization": "Bearer " + runtime_token("group-a", "control")}).status_code == 403
    assert conn.post("/v1/runtime/group-a/oauth/refresh", json=body,
                     headers={"authorization": "Bearer " + runtime_token("group-a", "control")}).status_code == 403
    assert google.call_count == 0

    response = conn.post(path, json=body, headers=dm)
    assert response.status_code == 200
    assert response.json()["access_token"] == "ya29.NEW-ACCESS" and response.json()["refresh_token"] is None
    assert abs(response.json()["expires_at"] - time.time() - 3599) < 30
    sent = parse_qs(google.calls.last.request.content.decode())
    assert sent == {"client_id": ["google-id"], "client_secret": ["google-app-secret"],
                    "grant_type": ["refresh_token"], "refresh_token": ["1//REFRESH-SECRET"]}

    google.mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
    assert conn.post(path, json=body, headers=dm).status_code == 409
    # Squire's own misconfiguration must not tell every vault to demand a reconnect.
    google.mock(return_value=httpx.Response(401, json={"error": "invalid_client"}))
    assert conn.post(path, json=body, headers=dm).status_code == 503

    github = respx.post(GITHUB_TOKEN).mock(return_value=httpx.Response(200, json={"error": "bad_refresh_token"}))
    assert conn.post(path, json={"provider": "github", "refresh_token": "ghr_REFRESH-SECRET"}, headers=dm).status_code == 409
    github.mock(return_value=httpx.Response(200, json={"access_token": "ghu_NEW-ACCESS", "refresh_token": "ghr_ROTATED", "expires_in": 28800}))
    assert conn.post(path, json={"provider": "github", "refresh_token": "ghr_REFRESH-SECRET"}, headers=dm).json()["refresh_token"] == "ghr_ROTATED"
    for secret in ("REFRESH-SECRET", "NEW-ACCESS", "ghr_ROTATED", "app-secret"):
        assert secret not in caplog.text


def test_only_dm_runtimes_receive_the_vault_public_key(conn, monkeypatch):
    from control_api.pilot_lifecycle import set_runtime_variables

    def variables_for(runtime):
        with Session(get_engine()) as session:
            tenant = session.get(Tenant, runtime)
            tenant.railway_service_id, tenant.dek_set = "service", True
            clients = Mock()
            clients.railway.get_variable_names.return_value = ["SQUIRE_DEK"]
            clients.railway.ensure_runtime_bucket.return_value = "backup-runtime"
            set_runtime_variables(session, tenant, clients)
            return clients.railway.set_variables.call_args.args[1]

    with Session(get_engine()) as session:
        runtime_state(session)
        runtime_state(session, runtime="group-a", kind="group")
    public = Ed25519PrivateKey.from_private_bytes(SEED).public_key().public_bytes_raw()
    assert variables_for("tenant-a")["SQUIRE_VAULT_PUBKEY"] == base64.b64encode(public).decode() == vault_public_key()
    assert "SQUIRE_VAULT_PUBKEY" not in variables_for("group-a")
    # The private seed itself is never handed to any runtime.
    assert base64.b64encode(SEED).decode() not in json.dumps(variables_for("tenant-a"))
    monkeypatch.setenv("VAULT_SIGNING_KEY", "")
    get_settings.cache_clear()
    assert "SQUIRE_VAULT_PUBKEY" not in variables_for("tenant-a")


@respx.mock
def test_tokens_the_agent_never_received_are_revoked_at_the_provider(conn):
    owner(conn)
    respx.post(GOOGLE_TOKEN).mock(return_value=httpx.Response(200, json=GOOGLE_GRANT))
    respx.put(vault() + "/v1/connections/google_calendar").mock(side_effect=httpx.ConnectError("asleep"))
    revoked = respx.post("https://oauth2.googleapis.com/revoke").mock(return_value=httpx.Response(200))
    response = finish(conn, begin(conn)[1]["state"])
    assert response.status_code == 503 and "SECRET" not in response.text
    assert parse_qs(revoked.calls.last.request.content.decode()) == {"token": ["ya29.ACCESS-SECRET"]}


@respx.mock
def test_scoped_token_is_dm_only_confined_to_one_repository_and_maps_refusals(conn, caplog):
    caplog.set_level(logging.DEBUG)
    with Session(get_engine()) as session:
        runtime_state(session)
        runtime_state(session, runtime="group-a", kind="group")
    github = respx.post("https://api.github.com/applications/github-id/token/scoped").mock(
        return_value=httpx.Response(200, json={"token": "ghu_SCOPED-SECRET", "expires_at": "2027-01-01T00:00:00Z", "user": {"login": "octocat"}}))
    body = {"access_token": "ghu_ACCESS-SECRET", "repository": "octo-org/hello.world", "mint_key": mint_key("tenant-a")}
    path = "/v1/runtime/tenant-a/oauth/scoped"
    dm = {"authorization": "Bearer " + runtime_token("tenant-a", "control")}

    assert conn.post(path, json=body).status_code == 401
    assert conn.post(path, json=body, headers={"authorization": "Bearer " + runtime_token("tenant-a", "egress")}).status_code == 403
    assert conn.post("/v1/runtime/group-a/oauth/scoped", json=body,
                     headers={"authorization": "Bearer " + runtime_token("group-a", "control")}).status_code == 403
    for bad in ("hello-world", "octo-org/hello/world", "octo-org/", "octo org/hello", "octo-org/hello?x=1", "o/" + "x" * 200):
        assert conn.post(path, json={**body, "repository": bad}, headers=dm).status_code == 422
    # The runtime credential is readable by the agent; only the vault holds this runtime's key.
    for wrong in ("0" * 64, mint_key("group-a")):
        assert conn.post(path, json={**body, "mint_key": wrong}, headers=dm).status_code == 403
    assert mint_key("tenant-a") != mint_key("tenant-b") and re.fullmatch(r"[0-9a-f]{64}", mint_key("tenant-a"))
    assert github.call_count == 0

    response = conn.post(path, json=body, headers=dm)
    assert response.status_code == 200 and response.json() == {"token": "ghu_SCOPED-SECRET"}
    request = github.calls.last.request
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"github-id:github-app-secret").decode()
    # Exactly these: write for code and pull requests, read-only for test results. Anything more
    # (workflows above all) would widen what the agent can do.
    assert json.loads(request.content) == {"access_token": "ghu_ACCESS-SECRET", "target": "octo-org", "repositories": ["hello.world"],
                                           "permissions": {"contents": "write", "pull_requests": "write", "checks": "read",
                                                           "statuses": "read", "actions": "read"}}

    for status in (403, 404, 422):
        github.mock(return_value=httpx.Response(status, json={"message": "refused"}))
        assert conn.post(path, json=body, headers=dm).status_code == 409
    for failure in (httpx.Response(500), httpx.Response(401), httpx.Response(200, json={"token": ""}), httpx.Response(200, text="not json")):
        github.mock(return_value=failure)
        assert conn.post(path, json=body, headers=dm).status_code == 503
    github.mock(side_effect=httpx.ConnectError("down"))
    assert conn.post(path, json=body, headers=dm).status_code == 503
    for secret in ("ACCESS-SECRET", "SCOPED-SECRET", "app-secret"):
        assert secret not in caplog.text


@respx.mock
def test_restricted_tokens_the_vault_hands_back_are_revoked_and_never_reach_the_browser(conn):
    owner(conn)
    deleted = respx.delete("https://api.github.com/applications/github-id/token").mock(return_value=httpx.Response(204))
    grant = respx.delete("https://api.github.com/applications/github-id/grant").mock(return_value=httpx.Response(204))
    handed_back = lambda *tokens: httpx.Response(200, json={"ok": True, "revoke_tokens": list(tokens)})  # noqa: E731
    revoked = lambda: [json.loads(call.request.content) for call in deleted.calls]  # noqa: E731

    # Non-strings are skipped rather than sent to GitHub.
    saved = respx.post(vault() + "/v1/connections/github/settings").mock(return_value=handed_back("ghu_KILL-1", 7, "", "ghu_KILL-2"))
    response = conn.post("/v1/connections/github/settings", json={"resources": ["a/b"], "policies": {}})
    assert response.status_code == 200 and response.json() == {"ok": True}
    # Every save (and every connect) delivers the vault its minting key over the signed channel.
    assert json.loads(saved.calls.last.request.content)["mint_key"] == mint_key("tenant-a")
    assert "KILL" not in response.text
    assert revoked() == [{"access_token": "ghu_KILL-1"}, {"access_token": "ghu_KILL-2"}]
    assert deleted.calls.last.request.headers["authorization"] == "Basic " + base64.b64encode(b"github-id:github-app-secret").decode()
    assert grant.call_count == 0  # one repository's token, not the customer's whole connection

    respx.post(GITHUB_TOKEN).mock(return_value=httpx.Response(200, json={"access_token": "ghu_ACCESS-SECRET", "scope": ""}))
    respx.get("https://api.github.com/user").mock(return_value=httpx.Response(200, json={"login": "octocat"}))
    respx.put(vault() + "/v1/connections/github").mock(return_value=handed_back("ghu_KILL-3"))
    response = finish(conn, begin(conn, "github")[1]["state"], provider="github")
    assert response.json() == {"connected": True} and revoked()[-1] == {"access_token": "ghu_KILL-3"}

    # A GitHub outage must not fail the customer's own action, and still leaks nothing.
    respx.post(vault() + "/v1/connections/github/disconnect").mock(
        return_value=httpx.Response(200, json={"ok": True, "revoke_token": "ghu_WHOLE", "revoke_tokens": ["ghu_KILL-4"]}))
    response = conn.post("/v1/connections/github/disconnect", json={})
    assert response.json() == {"disconnected": True, "provider_revoked": True}
    assert revoked()[-1] == {"access_token": "ghu_KILL-4"} and json.loads(grant.calls.last.request.content) == {"access_token": "ghu_WHOLE"}
    # GitHub no longer knowing a token is the wanted outcome, not a failure.
    deleted.mock(return_value=httpx.Response(404))
    assert conn.post("/v1/connections/github/settings", json={"resources": ["a/b"], "policies": {}}).json() == {"ok": True}
    deleted.mock(side_effect=httpx.ConnectError("down"))
    before = len(deleted.calls)
    response = conn.post("/v1/connections/github/settings", json={"resources": ["a/b"], "policies": {}})
    # The choices are stored, but the customer is told the token may still work; the vault hands
    # it back again on the next save. One failed call, not one timeout per token.
    assert response.status_code == 200 and response.json() == {"ok": True, "revoke_failed": True}
    assert len(deleted.calls) == before + 1


@respx.mock
def test_gmail_uses_the_customers_own_google_app_and_only_the_vault_sees_tokens(conn, caplog):
    owner(conn)
    caplog.set_level(logging.DEBUG)
    saved = respx.put(vault() + "/v1/google-client").mock(return_value=httpx.Response(200, json={"ok": True}))
    client = respx.get(vault() + "/v1/google-client").mock(return_value=httpx.Response(200, json={"client_id": None}))
    exchanged = respx.post(vault() + "/v1/connections/gmail/exchange").mock(return_value=httpx.Response(200, json={"ok": True}))
    google = respx.post(GOOGLE_TOKEN)

    missing = conn.post("/v1/connections/gmail/start", json={})
    assert missing.status_code == 409 and "Google app" in missing.json()["detail"]
    codes = {"client_id": " 1-a.apps.googleusercontent.com ", "client_secret": "GOCSPX-THEIR-SECRET\n"}
    assert conn.post("/v1/connections/gmail/client", json=codes, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert conn.post("/v1/connections/gmail/client", json=codes).json() == {"saved": True}
    verify_signature(saved.calls.last.request, "tenant-a")
    assert json.loads(saved.calls.last.request.content) == {"client_id": "1-a.apps.googleusercontent.com", "client_secret": "GOCSPX-THEIR-SECRET"}
    saved.mock(return_value=httpx.Response(422, json={"error": "invalid google client"}))
    assert "do not look right" in conn.post("/v1/connections/gmail/client", json=codes).json()["detail"]

    client.mock(return_value=httpx.Response(200, json={"client_id": "1-a.apps.googleusercontent.com"}))
    read, send = "https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send"
    url = urlsplit(conn.post("/v1/connections/gmail/start", json={"access": ["send"]}).json()["authorize_url"])
    query = {key: values[0] for key, values in parse_qs(url.query).items()}
    assert url.netloc == "accounts.google.com" and query["client_id"] == "1-a.apps.googleusercontent.com"
    assert query["scope"].split() == ["openid", "email", send] and query["access_type"] == "offline"
    assert conn.post("/v1/connections/gmail/start", json={"access": []}).status_code == 422
    query = begin(conn, "gmail")[1]
    assert set(query["scope"].split()) == {"openid", "email", read, send}

    assert finish(conn, query["state"], provider="google_calendar").status_code == 400
    assert finish(conn, query["state"], provider="gmail").json() == {"connected": True}
    sent = json.loads(exchanged.calls.last.request.content)
    assert sent["code"] == "provider-one-time-code" and sent["redirect_uri"] == "http://testserver/dashboard"
    assert query["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(sent["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert finish(conn, query["state"], provider="gmail").status_code == 400  # single use
    exchanged.mock(return_value=httpx.Response(409, json={"error": "sign-in failed"}))
    failed = finish(conn, begin(conn, "gmail")[1]["state"], provider="gmail")
    assert failed.status_code == 409 and "Try again" in failed.json()["detail"]
    assert not google.called and "THEIR-SECRET" not in caplog.text

    # The tenant's refresh route adds SQUIRE's secret; it must never act for a customer's own app.
    assert conn.post("/v1/runtime/tenant-a/oauth/refresh", json={"provider": "gmail", "refresh_token": "x"},
                     headers={"Authorization": "Bearer " + runtime_token("tenant-a", "control")}).status_code == 422
    respx.post(vault() + "/v1/connections/gmail/disconnect").mock(return_value=httpx.Response(200, json={"ok": True, "revoke_token": "1//THEIRS"}))
    revoked = respx.post("https://oauth2.googleapis.com/revoke").mock(return_value=httpx.Response(200))
    assert conn.post("/v1/connections/gmail/disconnect", json={}).json() == {"disconnected": True, "provider_revoked": True}
    assert parse_qs(revoked.calls.last.request.content.decode()) == {"token": ["1//THEIRS"]}


@respx.mock
def test_the_owners_answer_to_google_reaches_the_vault(conn):
    owner(conn)
    decided = respx.post(vault() + "/v1/approvals/approval-1").mock(return_value=httpx.Response(200, json={"state": "done"}))
    for body, status in (({"decision": "approve", "choice": "DENY_ONCE"}, 422), ({"decision": "approve", "choice": "ALLOW_TOOL_ALWAYS", "question": "ab" * 8}, 200), ({"decision": "approve"}, 200)):
        assert conn.post("/v1/connections/approvals/approval-1", json=body).status_code == status
        if status == 200:
            assert json.loads(decided.calls.last.request.content) == body
