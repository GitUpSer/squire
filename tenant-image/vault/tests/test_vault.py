"""The real vault, in-process on ephemeral ports, against a fake Google/GitHub/control-api."""
import base64
import hashlib
import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
os.environ.setdefault("SQUIRE_BIN_DIR", str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "vault"))
import squire_vault  # noqa: E402

ACCESS, REFRESH, ACCESS2, CONTROL = "AT-SECRET-ONE", "RT-SECRET-ONE", "AT-SECRET-TWO", "c" * 40
SECRETS = (ACCESS, REFRESH, ACCESS2, CONTROL)
CAL, REPO = "primary@example.com", "acme/app"
EVENT = {"summary": "Lunch", "start": "2026-12-18T12:00:00Z", "end": "2026-12-18T13:00:00Z"}


class Fake:
    """Google, GitHub and control-api's refresh endpoint behind one port."""

    def __init__(self):
        self.valid = {ACCESS}
        self.refresh_status = 200
        self.installations = [{"id": 1}]
        self.gone = False  # the repository itself answers 404
        self.hang = False  # provider writes are received, then never answered in time
        self.calls = []  # (method, path, body)
        self.issues = {
            5: {"number": 5, "title": "Old title", "body": "text", "state": "open", "labels": [{"name": "bug"}],
                "assignees": [], "html_url": "https://github.example/acme/app/issues/5"},
            7: {"number": 7, "title": "A PR", "body": "", "state": "open", "labels": [], "assignees": [],
                "pull_request": {}, "html_url": "https://github.example/acme/app/pull/7"},
        }
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def answer(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else None
                fake.calls.append((self.command, self.path, body))
                status, out = fake.respond(self.command, self.path, body, self.headers.get("Authorization", ""))
                if fake.hang and self.command in ("POST", "PATCH") and "/oauth/" not in self.path:
                    time.sleep(1.5)
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:
                    pass

            do_GET = do_POST = do_PATCH = answer

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def respond(self, method, path, body, auth):
        path, _, query = path.partition("?")
        if path == "/v1/runtime/runtime-a/oauth/refresh":
            if auth != "Bearer " + CONTROL or body != {"provider": body["provider"], "refresh_token": REFRESH}:
                return 403, {}
            if self.refresh_status != 200:
                return self.refresh_status, {"detail": "invalid_grant " + REFRESH}
            self.valid = {ACCESS2}
            return 200, {"access_token": ACCESS2, "refresh_token": None, "expires_at": 4000000000}
        if auth.removeprefix("Bearer ") not in self.valid:
            return 401, {"message": "Bad credentials " + auth}
        if path == "/calendar/v3/users/me/calendarList":
            return 200, {"items": [{"id": CAL, "summary": "Personal", "accessRole": "owner"},
                                   {"id": "team@example.com", "summary": "Team", "accessRole": "reader"}]}
        if path.startswith("/calendar/v3/calendars/"):
            if method == "POST":
                return 200, {"id": "ev1", "htmlLink": "https://calendar.example/ev1"}
            return 200, {"items": [{"id": "e0", "summary": "Standup", "attendees": [{"email": "a@example.com"}]}]}
        if path == "/user/installations":
            return 200, {"installations": self.installations}
        if path == "/user/installations/1/repositories":
            return 200, {"repositories": [{"full_name": REPO}]}
        if path.startswith("/repos/acme/app"):
            if self.gone:
                return 404, {"message": "Not Found"}
            rest = path[len("/repos/acme/app"):]
            if rest == "":
                return 200, {"full_name": REPO}
            if rest == "/issues":
                return 200, list(self.issues.values())
            issue = self.issues.get(int(rest.rsplit("/", 1)[1]))
            if not issue:
                return 404, {"message": "Not Found"}
            if method == "PATCH":
                issue.update(body)
            return 200, issue
        return 404, {}

    def sent(self, method):
        return [call for call in self.calls if call[0] == method and "/oauth/" not in call[1]]


class Harness:
    def __init__(self, tmp_path, monkeypatch):
        self.clock = [1_800_000_000]
        monkeypatch.setattr(squire_vault, "now", lambda: self.clock[0])
        self.fake = Fake()
        self.key = Ed25519PrivateKey.generate()
        public = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.dir = tmp_path / "vault"
        self.dir.mkdir(mode=0o700)
        self.env = {"SQUIRE_RUNTIME_KIND": "dm", "SQUIRE_RUNTIME_ID": "runtime-a", "SQUIRE_VAULT_PUBKEY": base64.b64encode(public).decode(),
                    "SQUIRE_DEK": base64.b64encode(b"k" * 32).decode(), "CONTROL_API_URL": self.fake.url, "SQUIRE_CONTROL_TOKEN": CONTROL,
                    "SQUIRE_VAULT_GOOGLE_API": self.fake.url, "SQUIRE_VAULT_GITHUB_API": self.fake.url}
        monkeypatch.chdir(tmp_path)  # restored at teardown; the vault chdirs into its state dir
        squire_vault.open_state_dir(str(self.dir))
        self.vault = squire_vault.Vault(self.env)
        self.servers = squire_vault.serve(self.vault, 0, 0)
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.admin_port, self.agent_port = (server.server_address[1] for server in self.servers)
        self.bodies = []  # every response body, checked for leaked secrets at teardown
        self.nonce = 0

    def send(self, port, method, path, body=None, headers=None, raw=None, keep=True):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data or None, method=method, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                status, text = response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read().decode()
        if keep:
            self.bodies.append(text)
        return status, json.loads(text)

    def sign(self, method, path, data, runtime="runtime-a", stamp=None, key=None):
        self.nonce += 1
        stamp, nonce = str(stamp or self.clock[0]), f"{self.nonce:032x}"
        message = f"squire-vault-v1\n{runtime}\n{stamp}\n{nonce}\n{method}\n{path}\n{hashlib.sha256(data).hexdigest()}".encode()
        return {"X-Squire-Timestamp": stamp, "X-Squire-Nonce": nonce,
                "X-Squire-Signature": base64.b64encode((key or self.key).sign(message)).decode()}

    def admin(self, method, path, body=None, keep=True, **signing):
        data = json.dumps(body).encode() if body is not None else b""
        return self.send(self.admin_port, method, path, raw=data, headers=self.sign(method, path, data, **signing), keep=keep)

    def agent(self, method, path, body=None):
        return self.send(self.agent_port, method, path, body)

    def op(self, action, resource, **params):
        return self.agent("POST", "/op", {"action": action, "resource": resource, "params": params})[1]

    def connect(self, provider, policies, identity="owner@example.com"):
        scopes = [squire_vault.EVENTS_SCOPE, squire_vault.LIST_SCOPE] if provider == "google_calendar" else []
        assert self.admin("PUT", f"/v1/connections/{provider}", {"identity": identity, "scopes": scopes, "access_token": ACCESS,
                                                                  "refresh_token": REFRESH, "expires_at": 4000000000}) == (200, {"ok": True})
        self.policies(provider, policies)

    def policies(self, provider, policies):
        resource = CAL if provider == "google_calendar" else REPO
        body = {"resources": [resource], "policies": {action: {resource: mode} for action, mode in policies.items()}}
        assert self.admin("POST", f"/v1/connections/{provider}/settings", body) == (200, {"ok": True})

    def state(self):
        return self.admin("GET", "/v1/state")[1]

    def decide(self, approval_id, decision="approve"):
        return self.admin("POST", f"/v1/approvals/{approval_id}", {"decision": decision})


@pytest.fixture
def h(tmp_path, monkeypatch, capfd):
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    for server in harness.servers + [harness.fake.server]:
        server.shutdown()
        server.server_close()
    logs = "".join(capfd.readouterr())
    stored = (harness.dir / "vault.db").read_bytes() if (harness.dir / "vault.db").exists() else b""
    for secret in SECRETS:  # holds for EVERY test: no token in a response, a log line or the state file
        assert not any(secret in body for body in harness.bodies), secret
        assert secret not in logs, secret
        assert secret.encode() not in stored, secret
    assert "squire-vault: " in logs  # the capture really saw the vault's log lines


def test_admin_requests_must_be_signed_fresh_and_unreplayed(h):
    assert h.send(h.admin_port, "GET", "/v1/state")[0] == 401
    assert h.send(h.admin_port, "GET", "/v1/state", headers={"X-Squire-Timestamp": "x", "X-Squire-Nonce": "y", "X-Squire-Signature": "!!"})[0] == 401
    assert h.admin("GET", "/v1/state", key=Ed25519PrivateKey.generate())[0] == 401
    assert h.admin("GET", "/v1/state", runtime="runtime-b")[0] == 401
    assert h.admin("GET", "/v1/state", stamp=h.clock[0] - 121)[0] == 401
    assert h.admin("GET", "/v1/state", stamp=h.clock[0] + 121)[0] == 401
    headers = h.sign("GET", "/v1/state", b"")
    assert h.send(h.admin_port, "GET", "/v1/state", headers=headers)[0] == 200
    assert h.send(h.admin_port, "GET", "/v1/state", headers=headers)[0] == 401  # replayed nonce
    # A signature covers the body and the path: neither can be swapped under it.
    headers = h.sign("POST", "/v1/connections/github/settings", b"{}")
    assert h.send(h.admin_port, "POST", "/v1/connections/github/disconnect", raw=b"{}", headers=headers)[0] == 401
    assert h.send(h.admin_port, "POST", "/v1/connections/github/settings", raw=b'{"resources":[]}', headers=headers)[0] == 401
    # Nonces survive a restart (same directory, new process state).
    headers = h.sign("GET", "/v1/state", b"")
    assert h.send(h.admin_port, "GET", "/v1/state", headers=headers)[0] == 200
    restarted = squire_vault.Vault(h.env)
    with pytest.raises(squire_vault.Api) as refused:
        restarted.authenticate("GET", "/v1/state", b"", headers)
    assert refused.value.status == 401


def test_body_cap_on_both_listeners(h):
    big = b"x" * (squire_vault.MAX_BODY + 1)
    for port in (h.admin_port, h.agent_port):
        try:
            assert h.send(port, "POST", "/op", raw=big)[0] == 413
        except (urllib.error.URLError, ConnectionError):
            pass  # the vault answered 413 and closed without reading; the client may see only the reset


def test_agent_listener_has_no_admin_routes(h):
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    approval = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    assert h.agent("GET", "/v1/state")[0] == 404
    assert h.agent("PUT", "/v1/connections/github", {"identity": "x", "scopes": [], "access_token": "x"})[0] == 404
    assert h.agent("POST", "/v1/connections/google_calendar/settings", {"resources": [CAL], "policies": {"calendar.create_event": {CAL: "auto"}}})[0] == 404
    assert h.agent("POST", "/v1/connections/google_calendar/disconnect")[0] == 404
    assert h.agent("POST", f"/v1/approvals/{approval}", {"decision": "approve"})[0] == 404
    assert h.agent("POST", f"/op/{approval}", {"decision": "approve"})[0] == 404
    assert h.agent("GET", f"/op/{approval}")[1]["status"] == "pending"
    assert h.fake.sent("POST") == []
    assert h.send(h.admin_port, "POST", "/op", {"action": "calendar.read_events"})[0] == 401
    capabilities = h.agent("GET", "/capabilities")[1]["connections"][0]
    assert capabilities["policies"] == {"calendar.create_event": {CAL: "ask"}} and [r["id"] for r in capabilities["resources"]] == [CAL]


def test_off_ask_auto(h):
    h.connect("google_calendar", {"calendar.create_event": "off"})
    window = {"time_min": "2026-12-18T00:00:00Z", "time_max": "2026-12-19T00:00:00Z"}
    assert h.op("calendar.create_event", CAL, **EVENT) == {"status": "denied", "reason": "turned_off"}
    assert h.op("calendar.read_events", CAL, **window) == {"status": "denied", "reason": "turned_off"}  # no policy = off
    assert h.op("calendar.read_events", "team@example.com", **window)["reason"] == "resource_not_selected"
    assert h.op("calendar.invite_guests", CAL)["status"] == "denied"
    assert h.op("calendar.create_event", CAL, **EVENT, url="http://evil.example")["status"] == "denied"
    assert [call for call in h.fake.calls if "/events" in call[1]] == []

    h.policies("google_calendar", {"calendar.read_events": "auto", "calendar.create_event": "ask"})
    assert h.op("calendar.read_events", CAL, **window)["result"]["events"][0]["attendees"] == ["a@example.com"]
    assert h.op("calendar.create_event", CAL, **EVENT)["status"] == "approval_required"
    assert h.fake.sent("POST") == []

    h.policies("google_calendar", {"calendar.create_event": "auto"})
    assert h.op("calendar.create_event", CAL, **EVENT) == {"status": "done", "result": {"id": "ev1", "url": "https://calendar.example/ev1"}}
    (method, path, body), = h.fake.sent("POST")
    assert path == "/calendar/v3/calendars/primary%40example.com/events?sendUpdates=none" and body["summary"] == "Lunch"
    state = h.state()
    assert [(a["action"], a["mode"], a["outcome"], a["url"]) for a in state["activity"]] == [("calendar.create_event", "auto", "done", "https://calendar.example/ev1")]
    connection, = state["connections"]
    assert connection["status"] == "connected" and connection["identity"] == "owner@example.com"
    assert connection["resources"] == [{"id": CAL, "name": "Personal", "selected": True, "status": "ok"}]  # owner calendars only
    # Read actions cannot be "ask"; policies for unselected resources are refused.
    assert h.admin("POST", "/v1/connections/google_calendar/settings", {"resources": [CAL], "policies": {"calendar.read_events": {CAL: "ask"}}})[0] == 422
    assert h.admin("POST", "/v1/connections/google_calendar/settings", {"resources": [], "policies": {"calendar.create_event": {CAL: "auto"}}})[0] == 422
    assert h.admin("POST", "/v1/connections/google_calendar/settings", {"resources": ["nope"], "policies": {}})[0] == 422


def test_strictest_wins_for_an_event_with_guests(h):
    guests = {**EVENT, "attendees": ["guest@example.com"]}
    h.connect("google_calendar", {"calendar.create_event": "auto", "calendar.invite_guests": "ask"})
    asked = h.op("calendar.create_event", CAL, **guests)
    assert asked["status"] == "approval_required" and h.fake.sent("POST") == []
    approval, = h.state()["approvals"]
    assert approval["id"] == asked["approval_id"] and approval["preview"]["guests"] == ["guest@example.com"]
    assert approval["preview"]["sends_invitations"] is True and approval["preview"]["calendar"] == "Personal"
    assert h.decide(asked["approval_id"]) == (200, {"state": "done", "outcome": "done", "url": "https://calendar.example/ev1"})
    (method, path, body), = h.fake.sent("POST")
    assert path.endswith("sendUpdates=all") and body["attendees"] == [{"email": "guest@example.com"}]
    assert h.op("calendar.create_event", CAL, **EVENT)["status"] == "done"  # no guests: create_event alone decides

    h.policies("google_calendar", {"calendar.create_event": "auto"})  # invitations off
    assert h.op("calendar.create_event", CAL, **guests) == {"status": "denied", "reason": "turned_off"}
    assert len(h.fake.sent("POST")) == 2


def test_approval_is_bound_to_payload_single_use_and_expires(h):
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    first = h.op("calendar.create_event", CAL, **EVENT)
    assert h.op("calendar.create_event", CAL, **EVENT) == first  # same request, same approval
    assert first["expires_at"] == h.clock[0] + 1800
    other = h.op("calendar.create_event", CAL, **{**EVENT, "summary": "Dinner"})
    assert other["approval_id"] != first["approval_id"]
    assert h.decide(first["approval_id"])[1]["state"] == "done"
    assert h.fake.sent("POST")[0][2]["summary"] == "Lunch" and len(h.fake.sent("POST")) == 1
    assert h.decide(first["approval_id"])[0] == 409  # single use
    assert h.agent("GET", f"/op/{first['approval_id']}")[1] == {"status": "done", "result": {"id": "ev1", "url": "https://calendar.example/ev1"}}
    assert h.decide(other["approval_id"], "deny") == (200, {"state": "denied", "outcome": None, "url": None})
    assert h.decide(other["approval_id"])[0] == 409
    assert h.decide("0" * 32)[0] == 404 and h.agent("GET", "/op/" + "0" * 32)[0] == 404

    late = h.op("calendar.create_event", CAL, **{**EVENT, "summary": "Late"})["approval_id"]
    h.clock[0] += 1801
    assert h.decide(late)[0] == 409
    assert h.agent("GET", f"/op/{late}")[1]["status"] == "expired"
    assert h.state()["approvals"] == [] and len(h.fake.sent("POST")) == 1


def test_disabling_invitations_cancels_a_pending_invitation(h):
    h.connect("google_calendar", {"calendar.create_event": "ask", "calendar.invite_guests": "ask"})
    with_guests = h.op("calendar.create_event", CAL, **EVENT, attendees=["guest@example.com"])["approval_id"]
    without = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    h.policies("google_calendar", {"calendar.create_event": "ask", "calendar.invite_guests": "off"})
    assert [a["id"] for a in h.state()["approvals"]] == [without]
    assert h.decide(with_guests)[0] == 409
    assert h.agent("GET", f"/op/{with_guests}")[1]["status"] == "cancelled"
    assert h.fake.sent("POST") == []  # it never sends


def test_stale_github_issue_is_not_written(h):
    h.connect("github", {"github.update_issue": "ask", "github.close_issue": "ask"})
    update = h.op("github.update_issue", REPO, number=5, title="New title", labels=["bug", "p1"])["approval_id"]
    close = h.op("github.close_issue", REPO, number=5, state="closed")["approval_id"]
    preview = {a["id"]: a["preview"] for a in h.state()["approvals"]}
    assert preview[update] == {"repository": REPO, "number": 5, "title": "Old title", "changes": {
        "title": {"before": "Old title", "after": "New title"}, "labels": {"before": ["bug"], "after": ["bug", "p1"]}}}
    h.fake.issues[5]["title"] = "Edited by someone else"
    assert h.decide(update) == (200, {"state": "stale", "outcome": "stale", "url": None})
    assert h.fake.sent("PATCH") == [] and h.decide(update)[0] == 409
    # An unrelated field changing does not make the close stale.
    assert h.decide(close)[1] == {"state": "done", "outcome": "done", "url": "https://github.example/acme/app/issues/5"}
    assert h.fake.sent("PATCH") == [("PATCH", "/repos/acme/app/issues/5", {"state": "closed"})]
    assert [a["outcome"] for a in h.state()["activity"]] == ["done", "stale"]


@pytest.mark.parametrize("mode", ["ask", "auto"])
def test_pull_requests_cannot_be_edited(h, mode):
    h.connect("github", {"github.update_issue": mode, "github.close_issue": mode, "github.read": "auto"})
    assert h.op("github.update_issue", REPO, number=7, title="x") == {"status": "denied", "reason": "pull requests cannot be edited"}
    assert h.op("github.close_issue", REPO, number=7, state="closed")["status"] == "denied"
    assert h.fake.sent("PATCH") == [] and h.state()["approvals"] == []
    assert h.op("github.read", REPO, kind="issue", number=7)["result"]["issue"]["is_pull_request"] is True


def test_removed_repository_access(h):
    h.connect("github", {"github.read": "auto"})
    # A missing issue is not a missing repository.
    assert h.op("github.read", REPO, kind="issue", number=99) == {"status": "failed", "result": {"error": "provider returned 404"}}
    assert h.op("github.read", REPO, kind="issues")["status"] == "done"
    assert h.op("github.read", "acme/other", kind="issues")["reason"] == "resource_not_selected"
    assert h.op("github.read", "../../user", kind="issues")["status"] == "denied"
    h.fake.gone = True
    assert h.op("github.read", REPO, kind="issues") == {"status": "denied", "reason": "access_removed"}
    assert h.state()["connections"][0]["resources"] == [{"id": REPO, "name": REPO, "selected": True, "status": "access_removed"}]
    calls = len(h.fake.calls)
    assert h.op("github.read", REPO, kind="issues")["reason"] == "access_removed" and len(h.fake.calls) == calls


def test_awaiting_installation(h):
    h.fake.installations = []
    h.admin("PUT", "/v1/connections/github", {"identity": "octo", "scopes": [], "access_token": ACCESS, "refresh_token": REFRESH, "expires_at": None})
    assert h.state()["connections"][0]["status"] == "awaiting_installation"
    assert h.op("github.read", REPO, kind="issues") == {"status": "denied", "reason": "awaiting_installation"}


def test_expired_token_is_refreshed_once(h):
    h.connect("github", {"github.read": "auto"})
    h.fake.valid = set()  # the provider now rejects the stored token
    assert h.op("github.read", REPO, kind="issues")["status"] == "done"
    assert [call[2] for call in h.fake.calls if "/oauth/refresh" in call[1]] == [{"provider": "github", "refresh_token": REFRESH}]

    h.fake.valid, h.fake.refresh_status = set(), 409  # and now the refresh token is rejected too
    assert h.op("github.read", REPO, kind="issues") == {"status": "denied", "reason": "reconnect_required"}
    assert h.state()["connections"][0]["status"] == "reconnect_required"
    refreshes = len([call for call in h.fake.calls if "/oauth/refresh" in call[1]])
    assert h.op("github.read", REPO, kind="issues")["reason"] == "reconnect_required"
    assert len([call for call in h.fake.calls if "/oauth/refresh" in call[1]]) == refreshes == 2


def test_disconnect_cancels_and_returns_the_token_to_revoke(h):
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    h.connect("github", {"github.read": "auto"})
    pending = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    assert h.admin("POST", "/v1/connections/google_calendar/disconnect", keep=False) == (200, {"ok": True, "revoke_token": REFRESH})
    assert h.admin("POST", "/v1/connections/github/disconnect", keep=False) == (200, {"ok": True, "revoke_token": ACCESS})
    assert h.admin("POST", "/v1/connections/github/disconnect") == (200, {"ok": True, "revoke_token": None})
    assert h.decide(pending)[0] == 409 and h.fake.sent("POST") == []
    assert h.state() == {"connections": [], "approvals": [], "activity": []}
    assert h.op("calendar.create_event", CAL, **EVENT) == {"status": "denied", "reason": "not_connected"}
    assert h.admin("POST", "/v1/connections/google_calendar/settings", {"resources": [], "policies": {}})[0] == 404
    assert h.admin("PUT", "/v1/connections/dropbox", {})[0] == 404

    # Reconnecting bumps the version; a different identity starts with nothing selected.
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    assert h.state()["connections"][0]["version"] == 2
    waiting = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    h.admin("PUT", "/v1/connections/google_calendar", {"identity": "owner@example.com", "scopes": [squire_vault.EVENTS_SCOPE, squire_vault.LIST_SCOPE], "access_token": ACCESS, "refresh_token": None, "expires_at": None})
    connection = h.state()["connections"][0]
    assert connection["version"] == 3 and connection["policies"] == {"calendar.create_event": {CAL: "ask"}}
    assert h.decide(waiting)[0] == 409  # approvals of the old version are cancelled
    h.admin("PUT", "/v1/connections/google_calendar", {"identity": "someone-else@example.com", "scopes": [squire_vault.EVENTS_SCOPE, squire_vault.LIST_SCOPE], "access_token": ACCESS, "refresh_token": None, "expires_at": None})
    connection = h.state()["connections"][0]
    assert connection["policies"] == {} and [r["selected"] for r in connection["resources"]] == [False]


def test_ambiguous_timeout_is_unknown_and_never_retried(h, monkeypatch):
    monkeypatch.setattr(squire_vault, "TIMEOUT", 0.4)
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    approval = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    h.fake.hang = True
    assert h.decide(approval) == (200, {"state": "unknown", "outcome": "unknown", "url": None})
    assert len(h.fake.sent("POST")) == 1  # sent once, not again
    assert h.decide(approval)[0] == 409
    assert h.agent("GET", f"/op/{approval}")[1]["status"] == "unknown"
    assert h.state()["activity"][0]["outcome"] == "unknown" and len(h.fake.sent("POST")) == 1
    h.policies("google_calendar", {"calendar.create_event": "auto"})
    assert h.op("calendar.create_event", CAL, **EVENT) == {"status": "unknown", "result": {"error": "provider did not answer"}}
    assert len(h.fake.sent("POST")) == 2


def test_state_directory_must_be_a_private_real_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    good, loose, link = tmp_path / "good", tmp_path / "loose", tmp_path / "link"
    good.mkdir(mode=0o700)
    loose.mkdir(mode=0o700)
    loose.chmod(0o750)
    link.symlink_to(good)
    for bad in (loose, link, tmp_path / "missing", tmp_path / "file"):
        (tmp_path / "file").write_text("")
        with pytest.raises(SystemExit):
            squire_vault.open_state_dir(str(bad))
        assert Path.cwd() == tmp_path
    with monkeypatch.context() as patched:  # owned by somebody else
        patched.setattr(os, "geteuid", lambda: os.getuid() + 1)
        with pytest.raises(SystemExit):
            squire_vault.open_state_dir(str(good))
    squire_vault.open_state_dir(str(good))
    assert Path.cwd() == good


def test_group_and_legacy_runtimes_serve_nothing(tmp_path):
    # Would fail on the missing state directory / configuration if it got any further.
    assert squire_vault.main({"SQUIRE_RUNTIME_KIND": "group", "SQUIRE_VAULT_DIR": str(tmp_path / "missing")}) == 0
    assert squire_vault.main({}) == 0


def test_a_failed_save_is_never_reported_as_success(h, monkeypatch):
    h.connect("google_calendar", {"calendar.create_event": "auto"})
    monkeypatch.setattr(h.vault, "save", lambda: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    # The owner must not be told "saved" when a restart would bring the old settings back.
    assert h.admin("POST", "/v1/connections/google_calendar/settings", {"resources": [], "policies": {}})[0] == 500


def test_the_agent_listener_only_talks_to_the_agents_own_tools(h):
    h.connect("github", {"github.read": "auto"})
    op = {"action": "github.read", "resource": REPO, "params": {"kind": "issues"}}
    # A web page can POST to loopback only without a JSON content type; rebinding arrives with another Host.
    assert h.send(h.agent_port, "POST", "/op", op, headers={"Content-Type": "text/plain"})[0] == 415
    assert h.send(h.agent_port, "GET", "/capabilities", headers={"Host": "evil.example"})[0] == 403
    assert h.agent("POST", "/op", op)[1]["status"] == "done"


def test_an_agent_flood_is_refused_instead_of_queued(h):
    for _ in range(8):
        assert h.vault.agent_slots.acquire(blocking=False)
    assert h.agent("GET", "/capabilities")[0] == 429
    assert h.state()["connections"] == []  # the dashboard side is unaffected


def test_root_startup_takes_over_whatever_was_planted_at_the_state_path(tmp_path):
    uid, gid, path, target = os.getuid(), os.getgid(), tmp_path / "state", tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("untouched")
    for plant in (lambda: path.symlink_to(target), lambda: path.write_text("x"), lambda: None):
        plant()
        fd = squire_vault.prepare_state_dir(str(path), uid, gid)
        info = os.fstat(fd)
        os.close(fd)
        assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700 and not path.is_symlink()
        path.rmdir()
    assert (target / "keep").read_text() == "untouched"  # the symlink's target was never followed


def test_a_state_file_that_is_not_a_file_is_refused(h):
    h.state()
    (h.dir / "vault.db").unlink(missing_ok=True)
    (h.dir / "vault.db").mkdir()
    with pytest.raises(SystemExit):
        squire_vault.Vault(h.env)
    (h.dir / "vault.db").rmdir()
