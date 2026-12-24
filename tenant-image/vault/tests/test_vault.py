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
import urllib.parse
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
CLIENT_ID, CLIENT_SECRET = "123-abc.apps.googleusercontent.com", "GOCSPX-CLIENT-SECRET"
SECRETS = (ACCESS, REFRESH, ACCESS2, CONTROL, CLIENT_SECRET)
CAL, REPO, MAIL = "primary@example.com", "acme/app", "owner@example.com"
MINT = "ab" * 32  # what control-api derives for this runtime; only the vault may hold it
EVENT = {"summary": "Lunch", "start": "2026-12-18T12:00:00Z", "end": "2026-12-18T13:00:00Z"}


class Fake:
    """Google, GitHub and control-api's refresh and scoped-token endpoints behind one port."""

    def __init__(self):
        self.valid = {ACCESS}
        self.refresh_status = 200
        # Login cased unlike REPO's owner on purpose: GitHub names are case-insensitive.
        self.installations = [{"id": 1, "account": {"login": "Acme"}, "html_url": "https://github.com/organizations/Acme/settings/installations/1",
                               "permissions": {"issues": "write", "contents": "write", "pull_requests": "write"}}]
        self.scoped_status = 200
        self.scoped = set()  # repository-restricted tokens GitHub still accepts
        self.probe_status = None  # what GitHub answers a restricted token instead (rate limit, outage)
        self.minted = []  # every one ever issued
        self.gone = False  # the repository itself answers 404
        self.hang = False  # provider writes are received, then never answered in time
        self.calls = []  # (method, path, body)
        self.scope = f"openid email {squire_vault.GMAIL_READ} {squire_vault.GMAIL_SEND}"  # what Google grants for Gmail
        self.question_state = "STATE"  # names Google's current question
        self.ask = []  # Google's own approval choices for a send; empty = it does not ask
        self.mcp_answer = None  # (status, body) instead of a normal MCP answer
        self.sends_anyway = False  # with mcp_answer: the email went out even though the answer is an error
        self.headers = {}  # of the last request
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
                form = self.headers.get("Content-Type") == "application/x-www-form-urlencoded"
                body = dict(urllib.parse.parse_qsl(raw.decode())) if form else json.loads(raw) if raw else None
                fake.headers = dict(self.headers)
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

        self.mail = []  # arguments of every email actually sent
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
        if path == "/v1/runtime/runtime-a/oauth/scoped":
            if auth != "Bearer " + CONTROL or body.get("access_token") not in self.valid or body != {"access_token": body["access_token"], "repository": REPO, "mint_key": MINT}:
                return 403, {}
            if self.scoped_status != 200:
                return self.scoped_status, {"detail": "refused " + body["access_token"]}
            self.minted.append(f"SCOPED-TOKEN-{len(self.minted) + 1}")
            self.scoped.add(self.minted[-1])
            return 200, {"token": self.minted[-1]}
        if path == "/google-token":
            if (body["client_id"], body["client_secret"]) != (CLIENT_ID, CLIENT_SECRET):
                return 401, {"error": "invalid_client"}
            if body["grant_type"] == "refresh_token":
                if self.refresh_status != 200 or body["refresh_token"] != REFRESH:
                    return self.refresh_status, {"error": "invalid_grant"}
                self.valid = {ACCESS2}
                return 200, {"access_token": ACCESS2, "expires_in": 3600}
            if (body["code"], body["code_verifier"]) != ("one-time-code", "verifier"):
                return 400, {"error": "invalid_grant"}
            claims = base64.urlsafe_b64encode(json.dumps({"email": MAIL}).encode()).decode().rstrip("=")
            return 200, {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 3600, "scope": self.scope, "id_token": f"h.{claims}.s"}
        if self.probe_status and auth.removeprefix("Bearer ") in self.scoped:
            return self.probe_status, {}
        if auth.removeprefix("Bearer ") not in self.valid | self.scoped:
            return 401, {"message": "Bad credentials " + auth}
        if path == "/mcp/v1":
            return self.mcp(body["params"])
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

    def mcp(self, params):
        if self.mcp_answer:
            if self.sends_anyway:
                self.mail.append(params["arguments"])
            return self.mcp_answer
        done = lambda **found: (200, {"id": 1, "result": {"resultType": "complete", "structuredContent": found}})  # noqa: E731
        if params["name"] == "search_threads":
            return done(omittedContent={"omittedReasonCounts": []}, threads=[{"id": "t1", "messageCount": 1, "messages": [{"id": "m1", "subject": "Hello", "sender": "a@example.com", "internalDate": "x"}]}])
        if params["name"] == "get_thread":
            return done(id="t1", messageCount=1, messages=[{"id": "m1", "subject": "Hello", "plaintextBody": "b" * 9000, "attachments": [{"filename": "a.pdf"}]}])
        if self.ask and params.get("requestState") != self.question_state:
            field = {"title": "Allow Squire to use send_message?", "enum": self.ask, "enumNames": [name.title() for name in self.ask]}
            return 200, {"id": 1, "result": {"resultType": "input_required", "requestState": self.question_state, "inputRequests": {"approval_choice": {
                "params": {"message": "**Hi** to b@example.com", "requestedSchema": {"properties": {"approval_choice": field}}}}}}}
        self.mail.append(params["arguments"])
        return done(id="m9", threadId="t9", viewUrl="https://mail.example/m9")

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
                    "SQUIRE_VAULT_GOOGLE_API": self.fake.url, "SQUIRE_VAULT_GITHUB_API": self.fake.url,
                    "SQUIRE_VAULT_GMAIL_API": self.fake.url, "SQUIRE_VAULT_GOOGLE_TOKEN_URL": self.fake.url + "/google-token"}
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

    def connect(self, provider, policies, identity="owner@example.com", mint=True):
        self.mint = mint
        scopes = [squire_vault.EVENTS_SCOPE, squire_vault.LIST_SCOPE] if provider == "google_calendar" else []
        status, answer = self.admin("PUT", f"/v1/connections/{provider}", {"identity": identity, "scopes": scopes, "access_token": ACCESS,
                                                                            "refresh_token": REFRESH, "expires_at": 4000000000,
                                                                            **({"mint_key": MINT} if mint and provider == "github" else {})})
        assert status == 200 and answer["ok"] is True
        self.policies(provider, policies)
        return answer

    def policies(self, provider, policies, resources=None):
        resource = {"google_calendar": CAL, "github": REPO, "gmail": MAIL}[provider]
        body = {"resources": [resource] if resources is None else resources, "policies": {action: {resource: mode} for action, mode in policies.items()}}
        if provider == "github" and getattr(self, "mint", True):
            body["mint_key"] = MINT  # control-api adds it to every GitHub save
        status, answer = self.admin("POST", f"/v1/connections/{provider}/settings", body)
        assert status == 200 and answer["ok"] is True
        return answer

    def git_token(self, repo=REPO):
        return self.agent("POST", "/git-token", {"repo": repo})[1]

    def minted(self):
        return [call for call in self.fake.calls if call[1].endswith("/oauth/scoped")]

    def state(self):
        return self.admin("GET", "/v1/state")[1]

    def decide(self, approval_id, decision="approve", **choice):
        return self.admin("POST", f"/v1/approvals/{approval_id}", {"decision": decision, **choice})

    def connect_gmail(self, policies):
        assert self.admin("PUT", "/v1/google-client", {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}) == (200, {"ok": True})
        assert self.exchange() == (200, {"ok": True})
        self.policies("gmail", policies)

    def answer(self, approval_id, choice):
        """Press one of Google's choices on the card as it is now."""
        card = next(item for item in self.approvals() if item["id"] == approval_id)["preview"]
        return self.decide(approval_id, choice=choice, question=card["google"]["id"])

    def exchange(self, code="one-time-code"):
        return self.admin("POST", "/v1/connections/gmail/exchange", {"code": code, "code_verifier": "verifier", "redirect_uri": "https://app.example/dashboard"})

    def approvals(self):
        return self.state()["approvals"]


@pytest.fixture
def h(tmp_path, monkeypatch, capfd):
    harness = Harness(tmp_path, monkeypatch)
    yield harness
    for server in harness.servers + [harness.fake.server]:
        server.shutdown()
        server.server_close()
    logs = "".join(capfd.readouterr())
    stored = (harness.dir / "vault.db").read_bytes() if (harness.dir / "vault.db").exists() else b""
    for secret in SECRETS:  # holds for EVERY test: none of the vault's own tokens in a response
        assert not any(secret in body for body in harness.bodies), secret
    # Repository-restricted tokens are answers by design, but like the rest never a log line or plain on disk.
    for secret in SECRETS + tuple(harness.fake.minted):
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
    assert h.admin("POST", "/v1/connections/github/disconnect", keep=False) == (200, {"ok": True, "revoke_token": ACCESS, "revoke_tokens": []})
    assert h.admin("POST", "/v1/connections/github/disconnect") == (200, {"ok": True, "revoke_token": None, "revoke_tokens": []})
    assert h.decide(pending)[0] == 409 and h.fake.sent("POST") == []
    assert h.state() == {"connections": [], "approvals": [], "activity": [], "google_client": False}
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
    assert h.send(h.agent_port, "POST", "/git-token", {"repo": REPO}, headers={"Content-Type": "text/plain"})[0] == 415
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


def test_code_token_only_where_the_owner_turned_it_on(h):
    h.connect("github", {"github.read": "auto", "github.update_issue": "auto"})
    assert h.git_token() == {"status": "denied", "reason": "turned_off"}  # no policy = off
    h.policies("github", {"github.code": "off"})
    assert h.git_token() == {"status": "denied", "reason": "turned_off"}
    assert h.git_token("acme/other")["reason"] == "resource_not_selected"
    assert h.git_token("../../user")["status"] == "denied" and h.agent("POST", "/git-token", {})[1]["status"] == "denied"
    assert h.minted() == []
    # It is a switch: there is nothing to preview, so "Ask me first" does not exist for it.
    assert h.admin("POST", "/v1/connections/github/settings", {"resources": [REPO], "policies": {"github.code": {REPO: "ask"}}})[0] == 422
    assert h.policies("github", {"github.code": "auto"}) == {"ok": True, "revoke_tokens": []}
    # Never through /op: the vault itself does nothing with code.
    assert h.op("github.code", REPO) == {"status": "denied", "reason": "unknown action or resource"}

    assert h.git_token() == {"status": "done", "token": "SCOPED-TOKEN-1"}
    assert [call[2] for call in h.minted()] == [{"access_token": ACCESS, "repository": REPO, "mint_key": MINT}]
    assert [(a["action"], a["resource"], a["mode"], a["outcome"], a["url"]) for a in h.state()["activity"]] == [("github.code", REPO, "auto", "done", None)]
    assert b"SCOPED-TOKEN-1" not in (h.dir / "vault.db").read_bytes()
    # Asked again: the stored one, checked against GitHub with that token, and nothing new minted or recorded.
    assert h.git_token()["token"] == "SCOPED-TOKEN-1" and len(h.minted()) == 1 and len(h.state()["activity"]) == 1
    # A remote spelled with different casing is the same repository to GitHub.
    assert h.git_token("Acme/APP")["token"] == "SCOPED-TOKEN-1" and len(h.minted()) == 1
    restarted = squire_vault.Vault(h.env)  # and it survives a restart
    assert restarted.git_token({"repo": REPO})["token"] == "SCOPED-TOKEN-1" and len(h.minted()) == 1

    h.fake.scoped.clear()  # expired or revoked at GitHub
    assert h.git_token()["token"] == "SCOPED-TOKEN-2" and len(h.minted()) == 2
    assert h.state()["connections"][0]["code_pending"] == []


def test_turning_code_off_hands_back_the_token_for_revocation(h):
    h.connect("github", {"github.code": "auto"})
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    assert h.policies("github", {"github.code": "auto", "github.read": "auto"}) == {"ok": True, "revoke_tokens": []}  # still allowed
    assert h.policies("github", {"github.read": "auto"}) == {"ok": True, "revoke_tokens": ["SCOPED-TOKEN-1"]}
    assert h.git_token() == {"status": "denied", "reason": "turned_off"} and len(h.minted()) == 1
    # control-api's revocation may have failed: the token is handed back on every save until
    # GitHub itself says it is dead, and only then forgotten.
    assert h.policies("github", {"github.read": "auto"})["revoke_tokens"] == ["SCOPED-TOKEN-1"]
    h.fake.scoped.discard("SCOPED-TOKEN-1")
    assert h.policies("github", {"github.read": "auto"})["revoke_tokens"] == [] and h.vault.all("SELECT * FROM issued") == []
    h.policies("github", {"github.code": "auto"})
    assert h.git_token()["token"] == "SCOPED-TOKEN-2"
    assert h.policies("github", {}, resources=[]) == {"ok": True, "revoke_tokens": ["SCOPED-TOKEN-2"]}  # repository unticked
    assert h.git_token()["reason"] == "resource_not_selected" and len(h.minted()) == 2
    h.fake.scoped.discard("SCOPED-TOKEN-2")
    # Settings of another service never touch GitHub's code tokens.
    h.policies("github", {"github.code": "auto"})
    assert h.git_token()["token"] == "SCOPED-TOKEN-3"
    assert h.connect("google_calendar", {"calendar.create_event": "auto"}) == {"ok": True}
    assert h.git_token()["token"] == "SCOPED-TOKEN-3" and len(h.minted()) == 3


@pytest.mark.parametrize("status", [403, 404, 500])
def test_a_token_github_has_not_declared_dead_is_never_forgotten(h, status):
    # 403 is also GitHub's rate-limit answer, which the agent can provoke with the token it holds.
    h.connect("github", {"github.code": "auto"})
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    h.fake.probe_status = status
    assert h.git_token() == {"status": "failed", "result": {"error": "code access unavailable"}} and len(h.minted()) == 1
    assert h.policies("github", {"github.read": "auto"})["revoke_tokens"] == ["SCOPED-TOKEN-1"]  # "Off" still reaches it


def test_only_a_vault_that_was_given_the_minting_key_asks_for_tokens(h):
    h.connect("github", {"github.code": "auto"}, mint=False)  # connected before code access existed
    assert h.git_token() == {"status": "denied", "reason": "code_access_not_set_up"} and h.minted() == []
    h.mint = True
    h.policies("github", {"github.code": "auto"})  # any save delivers it
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    assert MINT.encode() not in (h.dir / "vault.db").read_bytes()


def test_identity_change_and_disconnect_drop_code_tokens(h):
    assert h.connect("github", {"github.code": "auto"}) == {"ok": True, "revoke_tokens": []}
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    assert h.connect("github", {"github.code": "auto"}) == {"ok": True}  # same account again: kept
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    assert h.connect("github", {"github.code": "auto"}, identity="someone-else") == {"ok": True, "revoke_tokens": ["SCOPED-TOKEN-1"]}
    assert h.git_token()["token"] == "SCOPED-TOKEN-2"
    assert h.admin("POST", "/v1/connections/github/disconnect", keep=False)[1]["revoke_tokens"] == ["SCOPED-TOKEN-2"]
    assert h.git_token() == {"status": "denied", "reason": "not_connected"}
    assert h.vault.all("SELECT * FROM issued") == [] and len(h.minted()) == 2


def test_code_needs_the_apps_new_permissions_accepted(h):
    h.fake.installations[0]["permissions"] = {"issues": "write", "contents": "read"}  # installed before code access existed
    h.connect("github", {"github.code": "auto", "github.read": "auto"})
    pending = [{"account": "Acme", "url": "https://github.com/organizations/Acme/settings/installations/1"}]
    assert h.state()["connections"][0]["code_pending"] == pending
    assert h.agent("GET", "/capabilities")[1]["connections"][0]["code_pending"] == pending
    assert h.git_token() == {"status": "denied", "reason": "code_access_not_accepted"} and h.minted() == []
    assert h.op("github.read", REPO, kind="issues")["status"] == "done"  # everything else still works
    # A restart forgets the in-memory list; the next ask rebuilds it before answering.
    assert squire_vault.Vault(h.env).git_token({"repo": REPO})["reason"] == "code_access_not_accepted"
    # Only GitHub's own pages are ever offered as a link.
    h.fake.installations[0]["html_url"] = "https://evil.example/x"
    h.vault.listed.clear()
    assert h.state()["connections"][0]["code_pending"] == [{"account": "Acme", "url": None}]

    h.fake.installations[0]["permissions"] = {"contents": "write", "pull_requests": "write"}  # accepted on GitHub
    h.vault.listed.clear()
    assert h.git_token()["token"] == "SCOPED-TOKEN-1" and h.state()["connections"][0]["code_pending"] == []


def test_code_token_refusals_from_control_api_and_github(h):
    h.connect("github", {"github.code": "auto"})
    h.fake.scoped_status = 409
    assert h.git_token() == {"status": "denied", "reason": "code_access_not_granted"}
    h.fake.scoped_status = 500
    assert h.git_token() == {"status": "failed", "result": {"error": "code access unavailable"}}
    assert h.state()["activity"] == [] and h.vault.all("SELECT * FROM issued") == []
    h.fake.scoped_status = 200
    h.fake.valid = set()  # the vault's own token expired: refreshed first, and the fresh one is traded
    assert h.git_token()["token"] == "SCOPED-TOKEN-1"
    assert h.minted()[-1][2] == {"access_token": ACCESS2, "repository": REPO, "mint_key": MINT}
    h.fake.scoped.clear()
    h.fake.gone = True
    assert h.git_token() == {"status": "denied", "reason": "access_removed"} and len(h.minted()) == 3


LETTER = {"to": ["b@example.com"], "subject": "Hi", "body": "Text"}


def test_gmail_signs_in_with_the_customers_own_app_and_reads(h):
    assert h.exchange()[0] == 409  # no Google app yet
    for bad in ({}, {"client_id": "x", "client_secret": CLIENT_SECRET}, {"client_id": CLIENT_ID, "client_secret": "has space in it"}):
        assert h.admin("PUT", "/v1/google-client", bad)[0] == 422
    assert h.admin("GET", "/v1/google-client")[1] == {"client_id": None}
    h.connect_gmail({"gmail.read": "auto"})
    assert h.admin("GET", "/v1/google-client")[1] == {"client_id": CLIENT_ID}
    assert h.exchange("wrong-code")[0] == 409
    state = h.state()
    connection, = state["connections"]
    assert state["google_client"] is True and connection["identity"] == MAIL and connection["status"] == "connected"
    assert connection["resources"] == [{"id": MAIL, "name": MAIL, "selected": True, "status": "ok"}]
    # Gmail tokens come only from Google, never handed in; and the agent cannot reach any of this.
    assert h.admin("PUT", "/v1/connections/gmail", {"identity": "x", "scopes": [], "access_token": "x"})[0] == 404
    assert h.agent("GET", "/v1/google-client")[0] == h.agent("PUT", "/v1/google-client", {})[0] == 404

    found = h.op("gmail.read", MAIL, kind="search", q="from:a@example.com")["result"]
    assert found["omitted"] == {"omittedReasonCounts": []}
    assert found["threads"][0]["messages"] == [{"id": "m1", "sender": "a@example.com", "subject": "Hello"}]
    headers = {key.lower(): value for key, value in h.fake.headers.items()}
    assert headers["mcp-method"] == "tools/call" and headers["mcp-name"] == "search_threads"  # Google refuses calls without them
    message, = h.op("gmail.read", MAIL, kind="thread", thread_id="t1")["result"]["messages"]
    assert len(message["body"]) == 8000 and message["attachments"] == ["a.pdf"]
    assert h.op("gmail.read", MAIL, kind="thread")["status"] == "denied"
    assert h.op("gmail.send", MAIL, **LETTER) == {"status": "denied", "reason": "turned_off"}
    assert h.op("gmail.read", "someone@example.com", kind="search")["reason"] == "resource_not_selected"
    h.fake.mcp_answer = 200, {"id": 1, "result": {"resultType": "input_required"}}
    assert h.op("gmail.read", MAIL, kind="search")["status"] == "failed"


def test_send_only_gmail_cannot_read(h):
    h.fake.scope = f"openid email {squire_vault.GMAIL_SEND}"
    h.connect_gmail({"gmail.read": "auto", "gmail.send": "auto"})
    assert h.op("gmail.read", MAIL, kind="search") == {"status": "denied", "reason": "missing_scope"}
    assert h.op("gmail.send", MAIL, **LETTER)["status"] == "done"
    h.fake.scope = "openid email"  # the customer unticked everything at Google
    assert h.exchange()[0] == 409


def test_email_waits_for_approval_and_a_changed_recipient_needs_a_new_one(h):
    h.connect_gmail({"gmail.send": "ask"})
    h.fake.ask = ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]
    for bad in ({"to": []}, {"to": ["not an address"]}, {"to": ["b\u202e@example.com"]}, {"subject": "a\nBcc: x@example.com"}, {"attachments": ["x"]}):
        assert h.op("gmail.send", MAIL, **{**LETTER, **bad})["status"] == "denied"
    first = h.op("gmail.send", MAIL, **LETTER, bcc=["c@example.com"])
    other = h.op("gmail.send", MAIL, **{**LETTER, "to": ["z@example.com"]})
    assert first["status"] == other["status"] == "approval_required" and first["approval_id"] != other["approval_id"]
    assert h.fake.mail == [] and not [call for call in h.fake.calls if call[1] == "/mcp/v1"]  # nothing is even tried before the owner's yes
    preview = h.approvals()[0]["preview"]
    assert preview == {"from": MAIL, "to": ["b@example.com"], "cc": [], "bcc": ["c@example.com"], "subject": "Hi", "body": "Text", "is_reply": False}
    assert h.decide(first["approval_id"], choice="ALLOW_ONCE", question="ab" * 8)[0] == 409  # Google has not asked anything yet
    # Google has a question of its own. The owner has not seen it, so it goes on the card instead of being answered.
    assert h.decide(first["approval_id"]) == (200, {"state": "pending", "outcome": None, "url": None})
    assert h.fake.mail == [] and h.op("gmail.send", MAIL, **LETTER, bcc=["c@example.com"])["approval_id"] == first["approval_id"]
    card = next(item for item in h.approvals() if item["id"] == first["approval_id"])["preview"]
    shown = card["google"].pop("id")
    assert card == {**preview, "google": {"title": "Allow Squire to use send_message?", "message": "**Hi** to b@example.com",
                                          "choices": [{"id": name, "label": name.title()} for name in h.fake.ask]}}
    assert h.decide(first["approval_id"])[0] == 409 and h.fake.mail == []  # a double click is not an answer to what it brought up
    h.fake.question_state = "STATE-2"  # Google drops its first question and asks another
    assert h.decide(first["approval_id"], choice="ALLOW_ONCE", question=shown)[1]["state"] == "pending"
    assert h.decide(first["approval_id"], choice="ALLOW_ONCE", question=shown)[0] == 409 and h.fake.mail == []
    assert h.answer(first["approval_id"], "ALLOW_ONCE") == (200, {"state": "done", "outcome": "done", "url": "https://mail.example/m9"})
    assert h.fake.calls[-1][2]["params"]["inputResponses"]["approval_choice"]["content"] == {"approval_choice": "ALLOW_ONCE"}
    assert h.fake.calls[-1][2]["params"]["requestState"] == "STATE-2"  # the very question the owner saw
    assert h.fake.mail == [{**LETTER, "bcc": ["c@example.com"]}]
    assert h.decide(first["approval_id"])[0] == 409 and len(h.fake.mail) == 1
    h.policies("gmail", {"gmail.send": "off"})
    assert h.decide(other["approval_id"])[0] == 409 and len(h.fake.mail) == 1


def test_automatic_email_that_google_questions_goes_to_the_owner(h):
    h.connect_gmail({"gmail.send": "auto"})
    h.fake.ask = ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]
    asked = h.op("gmail.send", MAIL, **LETTER)
    assert asked["status"] == "approval_required" and h.fake.mail == []
    tries = len(h.fake.calls)
    assert h.op("gmail.send", MAIL, **LETTER)["approval_id"] == asked["approval_id"] and len(h.fake.calls) == tries
    approval, = h.approvals()
    assert [item["id"] for item in approval["preview"]["google"]["choices"]] == h.fake.ask
    assert approval["preview"]["google"]["message"] == "**Hi** to b@example.com"
    assert h.answer(asked["approval_id"], "ALLOW_AUDIENCE_ALWAYS")[0] == 422  # not offered
    assert h.answer(asked["approval_id"], "DENY_ONCE")[0] == 422  # a refusal is decision=deny
    assert h.answer(asked["approval_id"], "ALLOW_TOOL_ALWAYS")[1]["state"] == "done"
    assert h.fake.calls[-1][2]["params"]["inputResponses"]["approval_choice"]["content"] == {"approval_choice": "ALLOW_TOOL_ALWAYS"}
    assert len(h.fake.mail) == 1
    refused = h.op("gmail.send", MAIL, **{**LETTER, "subject": "Second"})
    assert h.decide(refused["approval_id"], "deny")[1]["state"] == "denied" and len(h.fake.mail) == 1


def test_an_identical_automatic_email_is_sent_once(h):
    h.connect_gmail({"gmail.send": "auto"})
    assert h.op("gmail.send", MAIL, **LETTER) == {"status": "done", "result": {"id": "m9", "thread_id": "t9", "url": "https://mail.example/m9"}}
    assert h.op("gmail.send", MAIL, **LETTER)["reason"].startswith("already_sent")
    assert h.op("gmail.send", MAIL, **{**LETTER, "subject": "Other"})["status"] == "done"
    h.clock[0] += squire_vault.RESEND_WINDOW + 1
    assert h.op("gmail.send", MAIL, **LETTER)["status"] == "done" and len(h.fake.mail) == 3
    assert h.op("gmail.send", MAIL, **LETTER, cc=[], bcc=[])["reason"].startswith("already_sent")
    # Refused outright: nothing went out, so trying again is allowed.
    letter = {**LETTER, "subject": "Third"}
    refused = {"isError": True, "content": [{"text": "no " + LETTER["body"]}], "_meta": {"google.com/error": {"code": 400}}}
    for answer in ((429, {}), (200, {"id": 1, "result": refused}), (200, {"id": 1, "error": {"code": -32602}})):
        h.fake.mcp_answer = answer
        assert h.op("gmail.send", MAIL, **letter) == {"status": "failed", "result": {"error": "Google refused this request"}}
    # No clear answer: it may have gone out, so it is never repeated automatically.
    for answer in ((503, {}), (200, []), (200, {"id": 1, "error": {"code": -32603}}), (200, {"id": 1, "result": {"isError": True}}),
                   (200, {"id": 1, "result": {"isError": True, "_meta": {"google.com/error": {"code": 500}}}})):
        letter = {**letter, "subject": letter["subject"] + "+"}
        h.fake.mcp_answer = answer
        assert h.op("gmail.send", MAIL, **letter)["status"] == "unknown"
        h.fake.mcp_answer = None
        assert h.op("gmail.send", MAIL, **letter)["reason"].startswith("already_sent")
    assert len(h.fake.mail) == 3


def test_changing_settings_never_sends_an_email_twice(h):
    h.connect_gmail({"gmail.send": "ask"})
    waiting = h.op("gmail.send", MAIL, **LETTER)["approval_id"]
    h.policies("gmail", {"gmail.send": "auto"})
    assert h.op("gmail.send", MAIL, **LETTER)["status"] == "done"
    assert h.decide(waiting)[0] == 409 and h.approvals() == [] and len(h.fake.mail) == 1  # the old card went with it

    # An email that may have gone out stays "may have been sent", even if a later try is clearly refused.
    letter = {**LETTER, "subject": "Second"}
    h.fake.mcp_answer, h.fake.sends_anyway = (503, {}), True
    assert h.op("gmail.send", MAIL, **letter)["status"] == "unknown"
    h.policies("gmail", {"gmail.send": "ask"})
    card = h.op("gmail.send", MAIL, **letter)["approval_id"]
    assert h.approvals()[0]["preview"]["already_sent"] is True  # the owner is warned before approving
    h.fake.mcp_answer, h.fake.sends_anyway = (429, {}), False
    assert h.decide(card)[1]["state"] == "failed"
    h.fake.mcp_answer = None
    h.policies("gmail", {"gmail.send": "auto"})
    assert h.op("gmail.send", MAIL, **letter)["reason"].startswith("already_sent") and len(h.fake.mail) == 2


def test_switching_to_automatic_does_not_create_an_event_twice(h):
    h.connect("google_calendar", {"calendar.create_event": "ask"})
    waiting = h.op("calendar.create_event", CAL, **EVENT)["approval_id"]
    h.policies("google_calendar", {"calendar.create_event": "auto"})
    assert h.op("calendar.create_event", CAL, **EVENT)["status"] == "done"
    assert h.decide(waiting)[0] == 409 and len(h.fake.sent("POST")) == 1


def test_gmail_refreshes_with_the_customers_app_and_notices_a_dead_grant(h):
    h.connect_gmail({"gmail.read": "auto"})
    h.fake.valid = set()
    assert h.op("gmail.read", MAIL, kind="search")["status"] == "done"
    assert not [call for call in h.fake.calls if call[1].startswith("/v1/runtime/")]  # control-api is not involved
    h.fake.valid, h.fake.refresh_status = set(), 503
    assert h.op("gmail.read", MAIL, kind="search")["status"] == "failed"  # an outage is not a dead grant
    h.fake.refresh_status = 400
    assert h.op("gmail.read", MAIL, kind="search") == {"status": "denied", "reason": "reconnect_required"}
    h.fake.valid, h.fake.refresh_status = {ACCESS}, 200
    assert h.exchange()[0] == 200 and h.op("gmail.read", MAIL, kind="search")["status"] == "done"  # choices survive a reconnect
    # Another Google app means the old sign-in no longer works.
    h.admin("PUT", "/v1/google-client", {"client_id": "9-z.apps.googleusercontent.com", "client_secret": "GOCSPX-ANOTHER"})
    assert h.state()["connections"][0]["status"] == "reconnect_required"
    assert h.admin("POST", "/v1/connections/gmail/disconnect", keep=False) == (200, {"ok": True, "revoke_token": REFRESH})


def test_google_may_answer_as_an_event_stream(monkeypatch):
    class Answer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            data = b'data: {"method": "notifications/progress"}\n\nevent: message\ndata: {"id": 1,\ndata: "result": {}}\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert squire_vault.fetch("POST", f"http://127.0.0.1:{server.server_address[1]}/", {}, {})[:2] == (200, {"id": 1, "result": {}})
    finally:
        server.shutdown()
        server.server_close()
