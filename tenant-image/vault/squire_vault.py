"""Squire connections vault: holds the customer's Calendar/Gmail/GitHub tokens and
enforces the Off / Ask me first / Automatic settings.

Runs as its own Linux user (`squire-vault`) so the agent (`hermes`) cannot read
the tokens or change policy. Two listeners:

  admin  [::]:8081       control-api only; every request is Ed25519-signed
  agent  127.0.0.1:8082  the agent's tools; can only ASK, never grant

The one credential that does reach the agent is a GitHub token restricted to a
single repository, and only where the owner turned on "Edit and merge code"
(see git_token). The long-lived tokens stay here.

Trust notes worth keeping in mind when editing:

  * Nothing in this container's environment is secret from the agent (it can
    read SQUIRE_DEK and SQUIRE_CONTROL_TOKEN). What protects the tokens is this
    process's uid and its 0700 directory; sealing only protects the volume and
    backups. Admin requests are trusted because of the signature, whose private
    key never reaches a tenant.
  * The state directory's PARENT belongs to the agent's user, who can rename
    the directory and plant another. So we chdir into it once at startup and
    use only relative paths afterwards. State is an in-memory SQLite database
    written out whole with an atomic rename: SQLite itself re-opens journals by
    absolute path, which would follow a re-pointed directory.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import pwd
import secrets
import shutil
import socket
import sqlite3
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

sys.path.insert(0, os.environ.get("SQUIRE_BIN_DIR", "/opt/squire/bin"))
import squire_secrets  # noqa: E402

MAX_BODY = 256 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
SKEW = 120  # seconds a signed request stays valid
NONCE_TTL = 300
APPROVAL_TTL = 1800
RESOURCE_TTL = 60
MAX_PENDING = 50  # the agent can ask as often as it likes; cap what that stores
TIMEOUT = 20
RESEND_WINDOW = 3600  # an identical automatic email inside this window is a repeat, not a new request
DB = "vault.db"  # relative on purpose: see the module docstring

EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
LIST_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
NEEDS_SCOPE = {"calendar.read_events": EVENTS_SCOPE, "calendar.create_event": EVENTS_SCOPE,
               "gmail.read": GMAIL_READ, "gmail.send": GMAIL_SEND}
ACTIONS = {  # action -> (provider, kind)
    "calendar.read_events": ("google_calendar", "read"),
    "calendar.create_event": ("google_calendar", "write"),
    "calendar.invite_guests": ("google_calendar", "write"),
    "gmail.read": ("gmail", "read"),
    "gmail.send": ("gmail", "write"),
    "github.read": ("github", "read"),
    "github.update_issue": ("github", "write"),
    "github.close_issue": ("github", "write"),
    # "Edit and merge code": not an operation the vault performs (so it is absent from
    # FIELDS and /op refuses it) but a per-repository GitHub token handed out by /git-token.
    "github.code": ("github", "token"),
}
STRICTNESS = {"off": 0, "ask": 1, "auto": 2}
REPO_RE = re.compile(r"(?!\.{1,2}/)[A-Za-z0-9_.-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+")
# Google requires AI agents to use its MCP servers instead of the REST APIs. They are stateless:
# every call repeats this block, and "elicitation" says we can put Google's questions to the owner.
MCP_VERSION = "2026-07-28"
MCP_META = {"io.modelcontextprotocol/protocolVersion": MCP_VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "Squire", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}}
# JSON-RPC errors that mean the call was turned away before it ran (bad request, headers or capability).
MCP_REFUSED = (-32700, -32600, -32601, -32602, -32020, -32021)
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS connection(provider TEXT PRIMARY KEY, identity TEXT, scopes TEXT,
    status TEXT, version INTEGER, tokens BLOB);
CREATE TABLE IF NOT EXISTS resource(provider TEXT, id TEXT, name TEXT, selected INTEGER DEFAULT 0,
    status TEXT DEFAULT 'ok', PRIMARY KEY(provider, id));
CREATE TABLE IF NOT EXISTS policy(provider TEXT, action TEXT, resource TEXT, mode TEXT,
    PRIMARY KEY(action, resource));
CREATE TABLE IF NOT EXISTS approval(id TEXT PRIMARY KEY, provider TEXT, action TEXT, resource TEXT,
    version INTEGER, params TEXT, phash TEXT, preview TEXT, state TEXT, created_at INTEGER,
    expires_at INTEGER, result TEXT);
CREATE TABLE IF NOT EXISTS execution(id TEXT PRIMARY KEY, at INTEGER, provider TEXT, action TEXT,
    resource TEXT, mode TEXT, outcome TEXT, url TEXT);
CREATE TABLE IF NOT EXISTS nonce(nonce TEXT PRIMARY KEY, at INTEGER);
CREATE TABLE IF NOT EXISTS issued(repo TEXT PRIMARY KEY, token BLOB);
CREATE TABLE IF NOT EXISTS sent(phash TEXT PRIMARY KEY, at INTEGER);
CREATE TABLE IF NOT EXISTS secret(name TEXT PRIMARY KEY, value BLOB);
"""


class Api(Exception):
    """An HTTP error answer."""

    def __init__(self, status, reason):
        self.status, self.reason = status, reason


class Denied(Exception):
    """Policy or input refused the operation; nothing was sent to the provider's write API."""

    def __init__(self, reason):
        self.reason = reason


class Failed(Exception):
    """A provider call did not succeed. outcome: failed | stale | unknown."""

    def __init__(self, outcome, reason):
        self.outcome, self.reason = outcome, reason


class Asked(Exception):
    """Google wants the owner's own yes before it acts; nothing has been done yet."""

    def __init__(self, question):
        self.question = question  # title, message and choices for the owner; state goes back to Google unread


def now():
    return int(time.time())


def log(message):
    print(f"squire-vault: {message}", file=sys.stderr, flush=True)


def open_state_dir(path):
    """chdir into the state directory, or refuse to start.

    O_NOFOLLOW + fstat on the handle we keep: the agent's user owns the parent
    and could swap a symlink or its own directory in between a check and a use.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SystemExit(f"squire-vault: state directory unusable: {exc.strerror}") from None
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise SystemExit("squire-vault: state directory must be mode 0700 and owned by this user")
    os.fchdir(fd)
    os.close(fd)


def prepare_state_dir(path, uid, gid):
    """As root: make `path` a 0700 directory owned by the vault user -> open handle.

    The agent's user owns the parent, so it may have planted a symlink, a file or
    its own directory here, and may keep swapping them while we look. Everything
    is checked on a no-follow handle; anything not ours is deleted, never adopted.
    """
    for _ in range(10):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:  # a symlink or a file: remove the name itself, never its target
            try:
                os.unlink(path)
            except OSError:
                pass
            continue
        owner = os.fstat(fd).st_uid
        if owner == 0:  # only root makes a root-owned directory: this is the one we just made
            os.fchown(fd, uid, gid)
            owner = uid
        if owner == uid:
            os.fchmod(fd, 0o700)
            return fd
        os.close(fd)
        # Planted by the agent's user. rmtree works through directory handles and refuses symlinks.
        shutil.rmtree(path, ignore_errors=True)
    raise SystemExit("squire-vault: state directory keeps being replaced; refusing to start")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # urllib would forward the Authorization header to the new host


# No proxies either: the bearer token goes to the fixed provider host and nowhere else.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def fetch(method, url, headers, body=None, form=False):
    """One request, never retried -> (status, parsed JSON or None, response headers).

    Error bodies are dropped rather than returned: callers report the status
    code only, so nothing a provider echoes back can reach a log or a result.
    """
    data = None if body is None else (urlencode(body) if form else json.dumps(body)).encode()
    headers = {"Accept": "application/json", "User-Agent": "squire-vault", **headers}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            status, raw, answered = response.status, response.read(MAX_RESPONSE), response.headers
    except urllib.error.HTTPError as exc:
        status, raw, answered = exc.code, b"", exc.headers
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        unsent = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
        # A write that may have left the box is "unknown": the caller must not repeat it.
        raise Failed("failed" if unsent or method == "GET" else "unknown", "provider did not answer") from None
    if answered.get("Content-Type", "").startswith("text/event-stream"):  # MCP may wrap its one answer in an event
        events = [b"".join(line[5:] for line in event.splitlines() if line.startswith(b"data:"))
                  for event in re.split(rb"\r?\n\r?\n", raw)]
        raw = next((event for event in reversed(events) if event), b"")  # progress notices may come before the answer
    try:
        return status, (json.loads(raw) if raw else None), answered
    except ValueError:
        return status, None, answered


def _is_time(value):
    try:
        return isinstance(value, str) and "T" in value and bool(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return False


def _strings(value, count, length, test=lambda item: True):
    return isinstance(value, list) and len(value) <= count and all(
        isinstance(item, str) and 0 < len(item) <= length and test(item) for item in value)


CHECKS = {
    "str": lambda v: isinstance(v, str) and len(v) <= 20000,
    "time": _is_time,
    "tz": lambda v: isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", v),
    "rules": lambda v: _strings(v, 20, 500, lambda s: s.startswith(("RRULE:", "EXRULE:", "RDATE", "EXDATE"))),
    "emails": lambda v: _strings(v, 100, 254, lambda s: s.isprintable() and re.fullmatch(r"[^@\s,<>]+@[^@\s,<>]+", s)),
    "line": lambda v: isinstance(v, str) and len(v) <= 500 and not re.search(r"[\r\n]", v),
    "id": lambda v: isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v),
    "page": lambda v: isinstance(v, str) and 0 < len(v) <= 1000,
    "mail_kind": lambda v: v in ("search", "thread"),
    "strs": lambda v: _strings(v, 50, 200),
    "int": lambda v: type(v) is int and 0 < v < 2**31,
    "kind": lambda v: v in ("issues", "pulls", "issue"),
    "list_state": lambda v: v in ("open", "closed", "all"),
    "issue_state": lambda v: v in ("open", "closed"),
}
FIELDS = {  # action -> param -> check ("!" = required)
    "calendar.read_events": {"time_min": "time!", "time_max": "time!", "q": "str"},
    "calendar.create_event": {"summary": "str!", "start": "time!", "end": "time!", "time_zone": "tz",
                              "description": "str", "location": "str", "recurrence": "rules", "attendees": "emails"},
    "gmail.read": {"kind": "mail_kind!", "q": "line", "page_token": "page", "thread_id": "id"},
    "gmail.send": {"to": "emails!", "cc": "emails", "bcc": "emails", "subject": "line!", "body": "str!", "reply_thread_id": "id"},
    "github.read": {"kind": "kind!", "number": "int", "state": "list_state"},
    "github.update_issue": {"number": "int!", "title": "str", "body": "str", "labels": "strs", "assignees": "strs"},
    "github.close_issue": {"number": "int!", "state": "issue_state!"},
}


def clean(action, params):
    """Validated copy of the agent's params. Unknown keys are refused so the
    approval hash covers exactly what will be sent."""
    spec = FIELDS[action]
    if not isinstance(params, dict) or set(params) - set(spec):
        raise Denied("invalid_params: allowed are " + ", ".join(spec))
    out = {}
    for key, check in spec.items():
        value = params.get(key)
        if value is None:
            if check.endswith("!"):
                raise Denied(f"invalid_params: {key} is required")
        elif not CHECKS[check.rstrip("!")](value):
            raise Denied(f"invalid_params: {key}")
        else:
            out[key] = value
    if action == "github.update_issue" and len(out) < 2:
        raise Denied("invalid_params: nothing to change")
    if action == "github.read" and out["kind"] == "issue" and "number" not in out:
        raise Denied("invalid_params: number is required")
    if action == "calendar.create_event" and not out["summary"].strip():
        raise Denied("invalid_params: summary is required")
    if action == "gmail.read" and out["kind"] == "thread" and "thread_id" not in out:
        raise Denied("invalid_params: thread_id is required")
    if action == "gmail.send":
        if not out["to"]:
            raise Denied("invalid_params: to is required")
        out = {key: value for key, value in out.items() if value != []}  # no cc and an empty cc are the same email
    return out


def required_actions(action, params):
    guests = action == "calendar.create_event" and params.get("attendees")
    return [action, "calendar.invite_guests"] if guests else [action]


def fingerprint(params):
    return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _names(items, key):
    return sorted(item[key] if isinstance(item, dict) else item for item in items or [])


class Vault:
    def __init__(self, env):
        try:
            self.runtime_id = env["SQUIRE_RUNTIME_ID"]
            self.pubkey = Ed25519PublicKey.from_public_bytes(base64.b64decode(env["SQUIRE_VAULT_PUBKEY"], validate=True))
            self.control_url = env["CONTROL_API_URL"].rstrip("/")
            self.control_token = env["SQUIRE_CONTROL_TOKEN"]
            self.dek = squire_secrets.load_dek(env)
        except (KeyError, ValueError, squire_secrets.DekError) as exc:
            raise SystemExit(f"squire-vault: incomplete configuration ({type(exc).__name__})") from None
        self.api = {
            "google_calendar": env.get("SQUIRE_VAULT_GOOGLE_API", "https://www.googleapis.com").rstrip("/"),
            "gmail": env.get("SQUIRE_VAULT_GMAIL_API", "https://gmailmcp.googleapis.com").rstrip("/"),
            "github": env.get("SQUIRE_VAULT_GITHUB_API", "https://api.github.com").rstrip("/"),
        }
        self.google_token_url = env.get("SQUIRE_VAULT_GOOGLE_TOKEN_URL", "https://oauth2.googleapis.com/token")
        # shortcut: one lock serialises every request, including provider calls (one
        # customer, a handful of requests a minute). It is also what makes "turn it
        # off" and "approve" unable to interleave. Split it if a tenant ever queues.
        self.lock = threading.RLock()
        # Agent requests take turns on their own lock first, so at most one of them
        # ever stands between the dashboard's "turn it off" and the main lock.
        self.agent_turn = threading.Lock()
        self.agent_slots = threading.BoundedSemaphore(8)  # a flood gets 429s, not threads
        self.listed = {}  # provider -> monotonic time its resources were last fetched
        # GitHub accounts whose installation has not accepted the app's code permissions yet:
        # [{"account", "url"}]. In memory only; every repository listing rebuilds it.
        self.code_pending = []
        self.db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        try:
            fd = os.open(DB, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            pass
        else:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                os.close(fd)
                raise SystemExit("squire-vault: state file is not a regular file; refusing to load it")
            with os.fdopen(fd, "rb") as handle:
                if info.st_uid != os.geteuid():
                    raise SystemExit("squire-vault: state file is not ours; refusing to load it")
                self.db.deserialize(handle.read())
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.saved = self.db.total_changes

    def save(self):
        if self.db.total_changes == self.saved:
            return
        fd = os.open(DB + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(self.db.serialize())
            handle.flush()
            os.fsync(fd)
        os.replace(DB + ".tmp", DB)
        self.saved = self.db.total_changes

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    # ---- admin authentication -------------------------------------------------

    def authenticate(self, method, path, raw, headers):
        stamp, nonce, signature = (headers.get(name) or "" for name in
                                   ("X-Squire-Timestamp", "X-Squire-Nonce", "X-Squire-Signature"))
        message = "\n".join(("squire-vault-v1", self.runtime_id, stamp, nonce, method, path,
                             hashlib.sha256(raw).hexdigest())).encode()
        try:
            signature = base64.b64decode(signature, validate=True)
        except ValueError:
            signature = b""
        # Same work on every path: always verify, then apply the cheap checks, one answer.
        try:
            self.pubkey.verify(signature.ljust(64, b"\0")[:64], message)
            valid = len(signature) == 64
        except InvalidSignature:
            valid = False
        valid &= bool(re.fullmatch(r"[0-9a-fA-F]{32}", nonce) and re.fullmatch(r"[0-9]{1,12}", stamp))
        valid = valid and abs(now() - int(stamp)) <= SKEW
        if valid:  # only authentic requests may use nonce storage
            try:
                self.db.execute("INSERT INTO nonce VALUES(?,?)", (nonce, now()))
            except sqlite3.IntegrityError:
                valid = False
        if not valid:
            raise Api(401, "unauthorized")

    # ---- tokens and provider calls --------------------------------------------

    def tokens(self, provider):
        sealed = self.one("SELECT tokens FROM connection WHERE provider=?", provider)["tokens"]
        return json.loads(squire_secrets.unseal_bytes(self.dek, sealed, "vault:" + provider))

    def seal(self, provider, tokens):
        return squire_secrets.seal_bytes(self.dek, json.dumps(tokens).encode(), "vault:" + provider)

    def reconnect_required(self, provider):
        self.db.execute("UPDATE connection SET status='reconnect_required' WHERE provider=?", (provider,))
        return Denied("reconnect_required")

    def refresh(self, provider):
        old = self.tokens(provider)
        if not old.get("refresh_token"):
            raise self.reconnect_required(provider)
        if provider == "gmail":  # the customer's own Google app: its secret is here, not at control-api
            status, body = self.google_token({"grant_type": "refresh_token", "refresh_token": old["refresh_token"]})
            if status in (400, 401):  # the grant is dead, or the customer deleted their Google app
                raise self.reconnect_required(provider)
            if not body:
                raise Failed("failed", "token refresh unavailable")
            new = {**self.google_tokens(body), "refresh_token": body.get("refresh_token") or old["refresh_token"]}
            self.db.execute("UPDATE connection SET tokens=? WHERE provider=?", (self.seal(provider, new), provider))
            return
        try:
            status, body, _ = fetch(
                "POST", f"{self.control_url}/v1/runtime/{quote(self.runtime_id, safe='')}/oauth/refresh",
                {"Authorization": "Bearer " + self.control_token},
                {"provider": provider, "refresh_token": old["refresh_token"]})
        except Failed:
            raise Failed("failed", "token refresh unavailable") from None
        if status == 200 and isinstance(body, dict) and isinstance(body.get("access_token"), str) and body["access_token"]:
            new = {"access_token": body["access_token"], "expires_at": body.get("expires_at"),
                   "refresh_token": body.get("refresh_token") or old["refresh_token"]}
            self.db.execute("UPDATE connection SET tokens=? WHERE provider=?", (self.seal(provider, new), provider))
        elif status == 409:  # control-api's only "the grant is dead" answer; 401/403/422/5xx are ours to fix
            raise self.reconnect_required(provider)
        else:
            raise Failed("failed", "token refresh unavailable")

    def google_client(self):
        """The customer's own Google app -> {"client_id", "client_secret"}, or None."""
        row = self.one("SELECT value FROM secret WHERE name='google_client'")
        return json.loads(squire_secrets.unseal_bytes(self.dek, row["value"], "vault:google_client")) if row else None

    def google_token(self, form):
        """Google's token endpoint with the customer's own app -> (status, answer or None if it holds no token)."""
        client = self.google_client()
        if not client:
            return 401, None
        try:
            status, body, _ = fetch("POST", self.google_token_url, {}, {**client, **form}, form=True)
        except Failed:
            return 503, None
        good = status == 200 and isinstance(body, dict) and isinstance(body.get("access_token"), str) and body["access_token"]
        return status, body if good else None

    @staticmethod
    def google_tokens(body):
        lifetime = body.get("expires_in")
        return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token"),
                "expires_at": now() + lifetime if type(lifetime) is int else None}

    def call(self, provider, method, path, body=None, extra=None):
        """Authenticated provider request. `path` is always built here from
        validated parts; the host is fixed. A 401 gets exactly one refresh."""
        for attempt in (0, 1):
            headers = {"Authorization": "Bearer " + self.tokens(provider)["access_token"], **(extra or {})}
            if provider == "github":
                headers.update(GITHUB_HEADERS)
            status, data, answered = fetch(method, self.api[provider] + path, headers, body)
            if status != 401:
                return status, data, answered
            if attempt == 0:  # a 401 was refused outright, so sending it again repeats nothing
                self.refresh(provider)
        raise self.reconnect_required(provider)

    def mcp(self, provider, tool, arguments, answer=None):
        """One Google MCP tool call -> its structured result.

        Google may reply with a question instead of acting. Answering is the owner's
        job, so it is raised as Asked. `answer` is what the owner chose for a question
        they were shown: {"state": that question's state, "choice": ...}. Google ties the
        state to these exact arguments, so it cannot approve anything else.
        """
        params = {"name": tool, "arguments": arguments, "_meta": MCP_META}
        if answer:
            params.update(requestState=answer["state"], inputResponses={
                "approval_choice": {"action": "accept", "content": {"approval_choice": answer["choice"]}}})
        status, data, _ = self.call(provider, "POST", "/mcp/v1", {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}, {
            "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MCP_VERSION,
            "Mcp-Method": "tools/call", "Mcp-Name": tool})
        data = data if isinstance(data, dict) else {}
        result, error = data.get("result"), data.get("error")
        if 300 <= status < 500 or (isinstance(error, dict) and error.get("code") in MCP_REFUSED):
            raise Failed("failed", "Google refused this request")
        if status >= 500 or not isinstance(result, dict):
            raise Failed("unknown", "Google did not confirm the outcome")  # it may have acted
        if result.get("resultType") == "input_required":
            try:
                ask = result["inputRequests"]["approval_choice"]["params"]
                field = ask["requestedSchema"]["properties"]["approval_choice"]
                question = {"title": str(field.get("title") or "")[:500], "message": str(ask.get("message") or "")[:5000],
                            "choices": [{"id": str(key), "label": str(label)[:100]} for key, label in
                                        zip(field["enum"], field.get("enumNames") or field["enum"])],
                            "id": hashlib.sha256(result["requestState"].encode()).hexdigest()[:16], "state": result["requestState"]}
            except (KeyError, TypeError, AttributeError):
                raise Failed("failed", "Google asked something Squire does not understand") from None
            raise Asked(question)
        if result.get("isError"):
            # Google may leave the code out; then nothing says the action did not happen.
            # Its text is never passed on: it can quote the message being sent.
            code = ((result.get("_meta") or {}).get("google.com/error") or {}).get("code")
            if type(code) is int and 400 <= code < 500:
                raise Failed("failed", "Google refused this request")
            raise Failed("unknown", "Google reported a problem and did not confirm the outcome")
        found = result.get("structuredContent")
        if not isinstance(found, dict):
            try:
                found = json.loads(result["content"][0]["text"])
            except (KeyError, IndexError, TypeError, ValueError):
                found = None
        return found if isinstance(found, dict) else {}

    def github(self, repo, method, path="", body=None):
        status, data, answered = self.call("github", method, f"/repos/{repo}{path}", body)
        if status in (403, 404):
            limited = answered.get("x-ratelimit-remaining") == "0" or answered.get("retry-after")
            # A missing issue is not a missing repository: ask about the repository itself.
            probe = self.call("github", "GET", f"/repos/{repo}")[0] if path and not limited else status
            if probe in (403, 404) and not limited:
                self.db.execute("UPDATE resource SET status='access_removed' WHERE provider='github' AND id=?", (repo,))
                raise Denied("access_removed")
        if status >= 300 or data is None:
            raise Failed("failed", f"provider returned {status}")
        return data

    # ---- selectable resources -------------------------------------------------

    def list_calendars(self):
        if LIST_SCOPE not in json.loads(self.one("SELECT scopes FROM connection WHERE provider='google_calendar'")["scopes"]):
            return None
        # shortcut: first 250 owned calendars; paginate if a customer exceeds it.
        status, data, _ = self.call("google_calendar", "GET", "/calendar/v3/users/me/calendarList?minAccessRole=owner&maxResults=250")
        if status != 200 or not isinstance(data, dict):
            raise Failed("failed", f"provider returned {status}")
        return {item["id"]: str(item.get("summary") or item["id"]) for item in data.get("items", [])
                if item.get("accessRole") == "owner" and isinstance(item.get("id"), str)}

    def list_repositories(self):
        # shortcut: first 100 installations; paginate if a customer ever has more.
        status, data, _ = self.call("github", "GET", "/user/installations?per_page=100")
        if status != 200 or not isinstance(data, dict):
            raise Failed("failed", f"provider returned {status}")
        items = [item for item in data.get("installations", []) if type(item.get("id")) is int]
        installations = [item["id"] for item in items]
        # An installation keeps its OLD permissions until its account's owner accepts the
        # app's new ones on GitHub; until then no code token can be minted for that account.
        pending = []
        for item in items:
            granted, account, url = item.get("permissions"), item.get("account"), item.get("html_url")
            login = account.get("login") if isinstance(account, dict) else None
            if isinstance(login, str) and not (isinstance(granted, dict) and granted.get("contents") == "write"
                                               and granted.get("pull_requests") == "write"):
                # The dashboard renders `url` as a link: GitHub's own pages only.
                pending.append({"account": login, "url": url if isinstance(url, str) and url.startswith("https://github.com/") else None})
        self.code_pending = pending
        self.db.execute("UPDATE connection SET status=? WHERE provider='github'",
                        ("connected" if installations else "awaiting_installation",))
        found = {}
        for installation in installations:
            for page in range(1, 51):  # 5,000 repositories per installation
                status, data, _ = self.call("github", "GET", f"/user/installations/{installation}/repositories?per_page=100&page={page}")
                if status != 200 or not isinstance(data, dict):
                    raise Failed("failed", f"provider returned {status}")
                repos = data.get("repositories", [])
                for repo in repos:
                    if isinstance(repo.get("full_name"), str) and REPO_RE.fullmatch(repo["full_name"]):
                        found[repo["full_name"]] = repo["full_name"]
                if len(repos) < 100:
                    break
        return found

    def refresh_resources(self, provider):
        connection = self.one("SELECT status FROM connection WHERE provider=?", provider)
        if provider == "gmail" or not connection or connection["status"] not in ("connected", "awaiting_installation"):
            return  # a Gmail connection has exactly one resource, its own mailbox: see gmail_exchange
        if provider in self.listed and time.monotonic() - self.listed[provider] < RESOURCE_TTL:
            return
        try:
            found = self.list_calendars() if provider == "google_calendar" else self.list_repositories()
        except (Denied, Failed):
            return  # keep showing the last known list
        self.listed[provider] = time.monotonic()
        if found is None:
            return
        for rid, name in found.items():
            self.db.execute("INSERT INTO resource(provider,id,name) VALUES(?,?,?) ON CONFLICT(provider,id) "
                            "DO UPDATE SET name=excluded.name, status='ok'", (provider, rid, name))
        for row in self.all("SELECT id, selected FROM resource WHERE provider=?", provider):
            if row["id"] not in found:  # a selected one stays visible so the owner sees why it stopped working
                self.db.execute("UPDATE resource SET status='access_removed' WHERE provider=? AND id=? AND selected=1", (provider, row["id"]))
                self.db.execute("DELETE FROM resource WHERE provider=? AND id=? AND selected=0", (provider, row["id"]))

    # ---- policy ---------------------------------------------------------------

    def mode_for(self, action, resource, params):
        modes = [self.one("SELECT mode FROM policy WHERE action=? AND resource=?", needed, resource)
                 for needed in required_actions(action, params)]
        return min((row["mode"] if row else "off" for row in modes), key=STRICTNESS.get)  # strictest wins

    def gate(self, action, resource, params, version=None):
        """The one check before any provider call -> the mode that applies."""
        provider = ACTIONS[action][0]
        connection = self.one("SELECT * FROM connection WHERE provider=?", provider)
        if not connection or connection["status"] == "disconnected":
            raise Denied("not_connected")
        if connection["status"] != "connected":
            raise Denied(connection["status"])
        if version is not None and connection["version"] != version:
            raise Denied("connection_changed")
        if NEEDS_SCOPE.get(action, "") not in ("", *json.loads(connection["scopes"])):
            raise Denied("missing_scope")
        row = self.one("SELECT selected, status FROM resource WHERE provider=? AND id=?", provider, resource)
        if not row or not row["selected"]:
            raise Denied("resource_not_selected")
        if row["status"] != "ok":
            raise Denied("access_removed")
        mode = self.mode_for(action, resource, params)
        if mode == "off":
            raise Denied("turned_off")
        return mode

    def cancel_pending(self, where, *args):
        self.db.execute("UPDATE approval SET state='cancelled' WHERE state='pending' AND " + where, args)

    def drop_issued(self):
        """Forget every stored code token -> their plain values, for the caller to revoke.

        Only for an account change or a disconnect, where the whole grant goes too.
        """
        dropped = [self.tokens_issued(row) for row in self.all("SELECT repo, token FROM issued")]
        self.db.execute("DELETE FROM issued")
        return dropped

    def probe(self, repo, token):
        """GitHub's answer to that token asking about its repository -> status, or None if unreachable."""
        try:
            return fetch("GET", f"{self.api['github']}/repos/{repo}", {**GITHUB_HEADERS, "Authorization": "Bearer " + token})[0]
        except Failed:
            return None

    def withdrawn(self):
        """Code tokens today's settings no longer allow -> the ones GitHub still accepts.

        Forgetting a token does not kill it: control-api (which has the app's client
        secret) revokes each one returned. A row is deleted only once GitHub itself
        says the token is dead (401), so a revocation that failed is handed back again
        by the next save instead of leaving a live token nobody remembers.
        """
        alive = []
        for row in self.all("SELECT repo, token FROM issued"):
            if self.mode_for("github.code", row["repo"], {}) == "auto":
                continue
            token = self.tokens_issued(row)
            if self.probe(row["repo"], token) == 401:
                self.db.execute("DELETE FROM issued WHERE repo=?", (row["repo"],))
            else:
                alive.append(token)
        return alive

    def keep_mint_key(self, body):
        # control-api sends this with every signed GitHub connect and settings save. Only the
        # vault can present it back (see git_token), so the agent cannot mint tokens itself.
        key = body.get("mint_key")
        if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key):
            self.db.execute("INSERT OR REPLACE INTO secret VALUES('mint_key',?)",
                            (squire_secrets.seal_bytes(self.dek, key.encode(), "vault:mint_key"),))

    def tokens_issued(self, row):
        # The repository is part of the seal's label, so a row cannot be passed off as another's.
        return squire_secrets.unseal_bytes(self.dek, row["token"], "vault:issued:" + row["repo"]).decode()

    # ---- actions --------------------------------------------------------------

    def calendar_read(self, calendar, params):
        query = {"timeMin": params["time_min"], "timeMax": params["time_max"], "singleEvents": "true",
                 "orderBy": "startTime", "maxResults": "50"}
        if "q" in params:
            query["q"] = params["q"]
        status, data, _ = self.call("google_calendar", "GET", f"/calendar/v3/calendars/{quote(calendar, safe='')}/events?{urlencode(query)}")
        if status != 200 or not isinstance(data, dict):
            raise Failed("failed", f"provider returned {status}")
        keep = ("id", "summary", "start", "end", "location", "description", "htmlLink", "status")
        return {"events": [{**{key: event.get(key) for key in keep}, "attendees": _names(event.get("attendees"), "email")}
                           for event in data.get("items", [])]}

    def calendar_create(self, calendar, params):
        zone = {"timeZone": params["time_zone"]} if "time_zone" in params else {}
        event = {"summary": params["summary"], "start": {"dateTime": params["start"], **zone},
                 "end": {"dateTime": params["end"], **zone}}
        event.update({key: params[key] for key in ("description", "location", "recurrence") if key in params})
        guests = params.get("attendees")
        if guests:
            event["attendees"] = [{"email": email} for email in guests]
        # Create only: Google's scope would also allow edits, so no other verb exists here.
        status, data, _ = self.call("google_calendar", "POST",
                                    f"/calendar/v3/calendars/{quote(calendar, safe='')}/events?sendUpdates={'all' if guests else 'none'}", event)
        if status not in (200, 201) or not isinstance(data, dict):
            raise Failed("failed", f"provider returned {status}")
        return {"id": data.get("id"), "url": data.get("htmlLink")}

    def gmail_read(self, params):
        def slim(item, body):
            keep = ("id", "date", "sender", "toRecipients", "ccRecipients", "subject", "snippet", "viewUrl")
            out = {key: item[key] for key in keep if key in item}
            if body:
                out["body"] = str(item.get("plaintextBody") or "")[:8000]
                out["attachments"] = _names(item.get("attachments"), "filename")
            return out
        try:
            if params["kind"] == "thread":
                data = self.mcp("gmail", "get_thread", {"threadId": params["thread_id"]})
                # shortcut: the 20 latest messages of a thread; add paging if longer ones matter.
                return {"thread_id": params["thread_id"], "message_count": data.get("messageCount"),
                        "messages": [slim(item, True) for item in data.get("messages", [])[-20:]]}
            query = {"pageSize": 20, **({"query": params["q"]} if "q" in params else {}),
                     **({"pageToken": params["page_token"]} if "page_token" in params else {})}
            data = self.mcp("gmail", "search_threads", query)
        except Asked:
            # shortcut: a company's Google rules can demand approval even to read; support it if a customer has one.
            raise Denied("google_requires_confirmation_to_read") from None
        return {"threads": [{"thread_id": item.get("id"), "message_count": item.get("messageCount"),
                             "messages": [slim(message, False) for message in item.get("messages", [])]}
                            for item in data.get("threads", [])], "next_page_token": data.get("nextPageToken"),
                **({"omitted": data["omittedContent"]} if "omittedContent" in data else {})}  # withheld by Google; the owner should hear

    def recently_sent(self, phash):
        return self.one("SELECT at FROM sent WHERE phash=? AND at>?", phash, now() - RESEND_WINDOW)

    def gmail_send(self, params, answer):
        names = {"to": "to", "cc": "cc", "bcc": "bcc", "subject": "subject", "body": "body", "reply_thread_id": "replyThreadId"}
        phash = fingerprint(params)
        earlier = self.recently_sent(phash)
        # Written down BEFORE sending, so a crash or a lost answer still counts as sent (see op).
        self.db.execute("INSERT OR REPLACE INTO sent VALUES(?,?)", (phash, now()))
        self.save()
        try:
            data = self.mcp("gmail", "send_message", {names[key]: value for key, value in params.items()}, answer)
        except (Asked, Denied, Failed) as exc:
            if getattr(exc, "outcome", None) != "unknown":  # this try sent nothing, but an earlier one may have
                self.db.execute("DELETE FROM sent WHERE phash=?", (phash,))
                if earlier:
                    self.db.execute("INSERT INTO sent VALUES(?,?)", (phash, earlier["at"]))
            raise
        return {"id": data.get("id"), "thread_id": data.get("threadId"), "url": data.get("viewUrl")}

    def github_read(self, repo, params):
        def slim(item, body):
            out = {"number": item.get("number"), "title": item.get("title"), "state": item.get("state"),
                   "url": item.get("html_url"), "author": (item.get("user") or {}).get("login"),
                   "labels": _names(item.get("labels"), "name"), "assignees": _names(item.get("assignees"), "login"),
                   "is_pull_request": "pull_request" in item or "head" in item}
            return {**out, "body": (item.get("body") or "")[:8000]} if body else out
        if params["kind"] == "issue":
            return {"issue": slim(self.github(repo, "GET", f"/issues/{params['number']}"), True)}
        items = self.github(repo, "GET", f"/{params['kind']}?state={params.get('state', 'open')}&per_page=30")
        return {params["kind"]: [slim(item, False) for item in items]}

    def issue(self, repo, number):
        """Current values of every editable field; pull requests are never editable."""
        item = self.github(repo, "GET", f"/issues/{number}")
        if "pull_request" in item:
            raise Denied("pull requests cannot be edited")
        return {"title": item.get("title"), "body": item.get("body") or "", "state": item.get("state"), "url": item.get("html_url"),
                "labels": _names(item.get("labels"), "name"), "assignees": _names(item.get("assignees"), "login")}

    def github_write(self, repo, params, before):
        current = self.issue(repo, params["number"])
        after = {key: value for key, value in params.items() if key != "number"}
        if before is not None and any(current[key] != before[key] for key in after):
            raise Failed("stale", "the issue changed after it was previewed")
        self.github(repo, "PATCH", f"/issues/{params['number']}", after)
        return {"number": params["number"], "url": current["url"]}

    def execute(self, action, resource, params, mode, before=None, answer=None):
        """Send one write, once, and record it -> (outcome, result, url). Asked passes through unrecorded."""
        try:
            result = (self.calendar_create(resource, params) if action == "calendar.create_event"
                      else self.gmail_send(params, answer) if action == "gmail.send"
                      else self.github_write(resource, params, before))
            outcome = "done"
        except Failed as exc:
            outcome, result = exc.outcome, {"error": exc.reason}
        except Denied as exc:
            if mode == "auto":
                raise  # nothing was sent and nobody approved anything: a plain refusal
            outcome, result = "failed", {"error": exc.reason}
        url = result.get("url")
        if not (isinstance(url, str) and url.startswith("https://")):
            url = None  # the dashboard renders this as a link
        self.db.execute("INSERT INTO execution VALUES(?,?,?,?,?,?,?,?)",
                        (secrets.token_hex(16), now(), ACTIONS[action][0], action, resource, mode, outcome, url))
        return outcome, result, url

    def preview(self, action, resource, params):
        if ACTIONS[action][0] == "github":
            current = self.issue(resource, params["number"])
            return {"repository": resource, "number": params["number"], "title": current["title"],
                    "changes": {key: {"before": current[key], "after": value} for key, value in params.items() if key != "number"}}
        if action == "gmail.send":
            return {"from": resource, "to": params["to"], "cc": params.get("cc", []), "bcc": params.get("bcc", []),
                    "subject": params["subject"], "body": params["body"], "is_reply": "reply_thread_id" in params,
                    **({"already_sent": True} if self.recently_sent(fingerprint(params)) else {})}
        name = self.one("SELECT name FROM resource WHERE provider='google_calendar' AND id=?", resource)["name"]
        guests = params.get("attendees", [])
        return {"calendar": name, "title": params["summary"], "start": params["start"], "end": params["end"],
                "time_zone": params.get("time_zone"), "recurrence": params.get("recurrence", []),
                "location": params.get("location"), "description": params.get("description"),
                "guests": guests, "sends_invitations": bool(guests)}

    # ---- agent API ------------------------------------------------------------

    def op(self, body):
        action, resource = body.get("action"), body.get("resource")
        try:
            if action not in FIELDS or not isinstance(resource, str):
                raise Denied("unknown action or resource")
            params = clean(action, body.get("params", {}))
            mode = self.gate(action, resource, params)
            if action == "calendar.read_events":
                return {"status": "done", "result": self.calendar_read(resource, params)}
            if action == "github.read":
                return {"status": "done", "result": self.github_read(resource, params)}
            if action == "gmail.read":
                return {"status": "done", "result": self.gmail_read(params)}
            version = self.one("SELECT version FROM connection WHERE provider=?", ACTIONS[action][0])["version"]
            phash, question = fingerprint(params), None
            row = self.one("SELECT id, expires_at, preview FROM approval WHERE state='pending' AND action=? AND resource=? "
                           "AND version=? AND phash=?", action, resource, version, phash)
            if mode == "auto" and not (row and "google" in json.loads(row["preview"])):
                if action == "gmail.send" and self.recently_sent(phash):
                    raise Denied("already_sent: this exact email was sent, or may have been, in the last hour")
                if row:  # asked for while it was "ask": doing it now must not leave a card that would do it again
                    self.cancel_pending("id=?", row["id"])
                    row = None
                try:
                    outcome, result, _ = self.execute(action, resource, params, "auto")
                    return {"status": outcome, "result": result}
                except Asked as exc:  # "automatic" here still needs the owner's yes at Google
                    question = exc.question
            if row:  # the same request asked again is the same approval
                return {"status": "approval_required", "approval_id": row["id"], "expires_at": row["expires_at"]}
            if self.one("SELECT count(*) AS n FROM approval WHERE state='pending'")["n"] >= MAX_PENDING:
                raise Denied("too many approvals are already waiting for the owner")
            approval_id, expires = secrets.token_hex(16), now() + APPROVAL_TTL
            preview = self.preview(action, resource, params)
            if question:
                preview["google"] = question
            self.db.execute("INSERT INTO approval VALUES(?,?,?,?,?,?,?,?,'pending',?,?,NULL)",
                            (approval_id, ACTIONS[action][0], action, resource, version, json.dumps(params), phash,
                             json.dumps(preview), now(), expires))
            return {"status": "approval_required", "approval_id": approval_id, "expires_at": expires}
        except Denied as exc:
            return {"status": "denied", "reason": exc.reason}
        except Failed as exc:
            return {"status": "failed", "result": {"error": exc.reason}}

    def git_token(self, body):
        """A GitHub token that works for `repo` only, for the agent's git and REST calls.

        The vault's own token never leaves: control-api trades it at GitHub for one
        restricted to this repository. One live token per repository is kept and
        handed out again while GitHub still accepts it.
        """
        repo = body.get("repo")
        try:
            if not (isinstance(repo, str) and REPO_RE.fullmatch(repo)):
                raise Denied("unknown repository")
            self.refresh_resources("github")  # also rebuilds code_pending, which a restart empties
            # GitHub ignores case in a remote's address; settings are stored under GitHub's own spelling.
            listed = self.one("SELECT id FROM resource WHERE provider='github' AND lower(id)=lower(?)", repo)
            repo = listed["id"] if listed else repo
            if self.gate("github.code", repo, {}) != "auto":
                raise Denied("turned_off")
            if repo.split("/")[0].lower() in (item["account"].lower() for item in self.code_pending):
                raise Denied("code_access_not_accepted")
            row = self.one("SELECT repo, token FROM issued WHERE repo=?", repo)
            if row:
                token = self.tokens_issued(row)
                # Asked with THAT token: proves it is neither expired nor revoked, and still reaches the repository.
                status = self.probe(repo, token)
                if status == 200:
                    return {"status": "done", "token": token}
                if status != 401:
                    # Only 401 proves the token dead. An outage, a rate limit (403) or a hidden
                    # repository (404) does not, and replacing a live token would leave one that
                    # "Off" could never revoke. The agent can provoke a rate limit on purpose.
                    raise Failed("failed", "code access unavailable")
            key = self.one("SELECT value FROM secret WHERE name='mint_key'")
            if not key:  # a connection made before code access existed: any settings save delivers it
                raise Denied("code_access_not_set_up")
            # With the vault's own token: refreshes it if expired and notices removed access.
            self.github(repo, "GET")
            try:
                # shortcut: if this answer is lost after GitHub minted, nobody holds that token and
                # nothing revokes it before it expires. Harmless while tokens expire; revisit if not.
                status, answer, _ = fetch(
                    "POST", f"{self.control_url}/v1/runtime/{quote(self.runtime_id, safe='')}/oauth/scoped",
                    {"Authorization": "Bearer " + self.control_token},
                    {"access_token": self.tokens("github")["access_token"], "repository": repo,
                     "mint_key": squire_secrets.unseal_bytes(self.dek, key["value"], "vault:mint_key").decode()})
            except Failed:
                raise Failed("failed", "code access unavailable") from None
            if status == 409:  # control-api's answer for "GitHub will not grant code access here"
                raise Denied("code_access_not_granted")
            token = answer.get("token") if status == 200 and isinstance(answer, dict) else None
            if not (isinstance(token, str) and token):
                raise Failed("failed", "code access unavailable")
            self.db.execute("INSERT OR REPLACE INTO issued VALUES(?,?)",
                            (repo, squire_secrets.seal_bytes(self.dek, token.encode(), "vault:issued:" + repo)))
            # One activity row per token minted, not per use: the vault cannot see what git does with it.
            self.db.execute("INSERT INTO execution VALUES(?,?,'github','github.code',?,'auto','done',NULL)",
                            (secrets.token_hex(16), now(), repo))
            return {"status": "done", "token": token}
        except Denied as exc:
            return {"status": "denied", "reason": exc.reason}
        except Failed as exc:
            return {"status": "failed", "result": {"error": exc.reason}}

    def op_status(self, approval_id):
        row = self.one("SELECT state, result FROM approval WHERE id=?", approval_id)
        if not row:
            raise Api(404, "not found")
        return {"status": row["state"], "result": json.loads(row["result"]) if row["result"] else None}

    # ---- admin API ------------------------------------------------------------

    def put_connection(self, provider, body):
        identity, scopes, access, refresh, expires = (body.get(key) for key in
                                                      ("identity", "scopes", "access_token", "refresh_token", "expires_at"))
        if not (isinstance(identity, str) and identity and isinstance(access, str) and access
                and isinstance(scopes, list) and all(isinstance(scope, str) for scope in scopes)
                and (refresh is None or isinstance(refresh, str)) and (expires is None or type(expires) is int)):
            raise Api(422, "invalid connection")
        old = self.one("SELECT identity FROM connection WHERE provider=?", provider)
        answer = {"ok": True}
        self.keep_mint_key(body)
        if not old or old["identity"] != identity:  # a different account must not inherit selections
            self.db.execute("DELETE FROM resource WHERE provider=?", (provider,))
            self.db.execute("DELETE FROM policy WHERE provider=?", (provider,))
            if provider == "github":  # nor the previous account's code tokens or pending notices
                answer["revoke_tokens"], self.code_pending = self.drop_issued(), []
        self.cancel_pending("provider=?", provider)
        sealed = self.seal(provider, {"access_token": access, "refresh_token": refresh, "expires_at": expires})
        self.db.execute("INSERT INTO connection VALUES(?,?,?,'connected',1,?) ON CONFLICT(provider) DO UPDATE SET "
                        "identity=excluded.identity, scopes=excluded.scopes, status='connected', "
                        "version=connection.version+1, tokens=excluded.tokens", (provider, identity, json.dumps(scopes), sealed))
        self.listed.pop(provider, None)
        return answer

    def put_google_client(self, body):
        """Keep the Google app the customer made for themselves (Google's "Personal mode")."""
        client = {key: body.get(key) for key in ("client_id", "client_secret")}
        if not (isinstance(client["client_id"], str) and re.fullmatch(r"[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com", client["client_id"])
                and isinstance(client["client_secret"], str) and re.fullmatch(r"[\x21-\x7e]{10,200}", client["client_secret"])):
            raise Api(422, "invalid google client")
        old = self.google_client()
        self.db.execute("INSERT OR REPLACE INTO secret VALUES('google_client',?)",
                        (squire_secrets.seal_bytes(self.dek, json.dumps(client).encode(), "vault:google_client"),))
        if old and old["client_id"] != client["client_id"]:  # tokens belong to the app that obtained them
            self.db.execute("UPDATE connection SET status='reconnect_required' WHERE provider='gmail' AND status='connected'")
        return {"ok": True}

    def gmail_exchange(self, body):
        """Finish a Gmail sign-in here, so neither the app's secret nor the tokens leave this container."""
        if not all(isinstance(body.get(key), str) and body[key] for key in ("code", "code_verifier", "redirect_uri")):
            raise Api(422, "invalid sign-in")
        _, data = self.google_token({"grant_type": "authorization_code",
                                     **{key: body[key] for key in ("code", "code_verifier", "redirect_uri")}})
        scopes = str((data or {}).get("scope") or "").split()
        if not {GMAIL_READ, GMAIL_SEND} & set(scopes):
            raise Api(409, "sign-in failed")
        try:
            # Unverified decode is fine ONLY because this came straight from Google's token endpoint over TLS.
            segment = data["id_token"].split(".")[1]
            identity = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))["email"]
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            raise Api(409, "sign-in failed") from None
        self.put_connection("gmail", {"identity": identity, "scopes": scopes, **self.google_tokens(data)})
        self.db.execute("INSERT OR IGNORE INTO resource(provider,id,name) VALUES('gmail',?,?)", (identity, identity))
        return {"ok": True}

    def disconnect(self, provider):
        row = self.one("SELECT tokens FROM connection WHERE provider=?", provider)
        revoke = None
        if row and row["tokens"]:
            tokens = self.tokens(provider)
            # Google revokes the whole grant from either token; fall back so one is always revoked.
            revoke = tokens["access_token"] if provider == "github" else tokens.get("refresh_token") or tokens["access_token"]
        self.db.execute("DELETE FROM resource WHERE provider=?", (provider,))
        self.db.execute("DELETE FROM policy WHERE provider=?", (provider,))
        self.cancel_pending("provider=?", provider)
        # The row stays (without tokens) only so `version` keeps counting up across reconnects.
        self.db.execute("UPDATE connection SET status='disconnected', tokens=NULL, identity='', scopes='[]' WHERE provider=?", (provider,))
        if provider == "github":
            # Revoking the grant at GitHub covers these too; they are listed so the caller can make sure.
            return {"ok": True, "revoke_token": revoke, "revoke_tokens": self.drop_issued()}
        return {"ok": True, "revoke_token": revoke}

    def settings(self, provider, body):
        connection = self.one("SELECT status FROM connection WHERE provider=?", provider)
        if not connection or connection["status"] == "disconnected":
            raise Api(404, "not connected")
        resources, policies = body.get("resources"), body.get("policies")
        if not (isinstance(resources, list) and all(isinstance(rid, str) for rid in resources) and isinstance(policies, dict)):
            raise Api(422, "invalid settings")
        self.refresh_resources(provider)
        known = {row["id"] for row in self.all("SELECT id FROM resource WHERE provider=?", provider)}
        if not set(resources) <= known:
            raise Api(422, "unknown resource")
        rows = []
        for action, modes in policies.items():
            if ACTIONS.get(action, ("",))[0] != provider or not isinstance(modes, dict):
                raise Api(422, "unknown action")
            # Only a write can wait for approval: a read has nothing to preview, and a code
            # token, once handed over, is used by git with nobody in between.
            allowed = ("off", "ask", "auto") if ACTIONS[action][1] == "write" else ("off", "auto")
            for rid, mode in modes.items():
                if rid not in resources or mode not in allowed:
                    raise Api(422, "invalid policy")
                rows.append((provider, action, rid, mode))
        self.db.execute("UPDATE resource SET selected=0 WHERE provider=?", (provider,))
        self.db.executemany("UPDATE resource SET selected=1 WHERE provider=? AND id=?", [(provider, rid) for rid in resources])
        self.db.execute("DELETE FROM policy WHERE provider=?", (provider,))
        self.db.executemany("INSERT INTO policy VALUES(?,?,?,?)", rows)
        for row in self.all("SELECT id, action, resource, params FROM approval WHERE state='pending' AND provider=?", provider):
            if row["resource"] not in resources or self.mode_for(row["action"], row["resource"], json.loads(row["params"])) == "off":
                self.cancel_pending("id=?", row["id"])
        if provider != "github":
            return {"ok": True}
        self.keep_mint_key(body)
        # "Off" must mean off now, not when the token expires: hand back every code token
        # these settings no longer allow so control-api revokes it at GitHub.
        return {"ok": True, "revoke_tokens": self.withdrawn()}

    def state(self, agent=False):
        for provider in ("google_calendar", "github"):
            self.refresh_resources(provider)
        connections = []
        for row in self.all("SELECT * FROM connection WHERE status!='disconnected' ORDER BY provider"):
            policies = {}
            for policy in self.all("SELECT action, resource, mode FROM policy WHERE provider=?", row["provider"]):
                policies.setdefault(policy["action"], {})[policy["resource"]] = policy["mode"]
            resources = [{"id": item["id"], "name": item["name"], "selected": bool(item["selected"]), "status": item["status"]}
                         for item in self.all("SELECT * FROM resource WHERE provider=? ORDER BY name", row["provider"])
                         if item["selected"] or not agent]
            connections.append({"provider": row["provider"], "identity": row["identity"], "status": row["status"],
                                "scopes": json.loads(row["scopes"]), "version": row["version"],
                                "resources": resources, "policies": policies})
            if row["provider"] == "github":
                connections[-1]["code_pending"] = self.code_pending
        if agent:
            return {"connections": connections}
        approvals = [{**{key: row[key] for key in ("id", "provider", "action", "resource", "state", "created_at", "expires_at")},
                      "preview": json.loads(row["preview"])}
                     for row in self.all("SELECT * FROM approval WHERE state='pending' ORDER BY created_at")]
        for approval in approvals:
            approval["preview"].get("google", {}).pop("state", None)
        activity = [dict(row) for row in self.all("SELECT * FROM execution ORDER BY at DESC, rowid DESC LIMIT 50")]
        return {"connections": connections, "approvals": approvals, "activity": activity, "google_client": bool(self.google_client())}

    def decide(self, approval_id, body):
        row = self.one("SELECT * FROM approval WHERE id=?", approval_id)
        if not row:
            raise Api(404, "not found")
        if body.get("decision") not in ("approve", "deny"):
            raise Api(422, "invalid decision")
        if row["state"] != "pending":
            raise Api(409, "approval is " + row["state"])
        if body["decision"] == "deny":
            self.db.execute("UPDATE approval SET state='denied' WHERE id=?", (approval_id,))
            return {"state": "denied", "outcome": None, "url": None}
        params, preview = json.loads(row["params"]), json.loads(row["preview"])
        # Google's question is only answered by a click that names it. A repeated or older click
        # was made before the owner saw what is on the card now, so it must not count.
        question, answer, choice = preview.get("google"), None, body.get("choice")
        if body.get("question") != (question["id"] if question else None):
            raise Api(409, "the approval changed")
        if question:
            if not str(choice).startswith("ALLOW_") or choice not in [item["id"] for item in question["choices"]]:
                raise Api(422, "invalid choice")
            answer = {"state": question["state"], "choice": choice}
        try:  # settings may have changed since it was requested; today's settings decide
            self.gate(row["action"], row["resource"], params, row["version"])
        except Denied:
            self.cancel_pending("id=?", approval_id)
            raise Api(409, "approval is cancelled") from None
        # Single use, and crash-safe: it stops being approvable before anything is sent.
        self.db.execute("UPDATE approval SET state='unknown' WHERE id=?", (approval_id,))
        self.save()
        before = {key: change["before"] for key, change in preview["changes"].items()} if "changes" in preview else None
        try:
            outcome, result, url = self.execute(row["action"], row["resource"], params, "ask", before, answer)
        except Asked as exc:  # nothing was sent: the card now carries Google's question and waits for the owner again
            self.db.execute("UPDATE approval SET state='pending', preview=?, expires_at=? WHERE id=?",
                            (json.dumps({**preview, "google": exc.question}), now() + APPROVAL_TTL, approval_id))
            return {"state": "pending", "outcome": None, "url": None}
        self.db.execute("UPDATE approval SET state=?, result=? WHERE id=?", (outcome, json.dumps(result), approval_id))
        return {"state": outcome, "outcome": outcome, "url": url}

    # ---- routing --------------------------------------------------------------

    def route(self, admin, method, path, raw, headers):
        if admin:
            self.authenticate(method, path, raw, headers)
        moment = now()
        self.db.execute("UPDATE approval SET state='expired' WHERE state='pending' AND expires_at<=?", (moment,))
        self.db.execute("DELETE FROM nonce WHERE at<?", (moment - NONCE_TTL,))
        self.db.execute("DELETE FROM sent WHERE at<?", (moment - RESEND_WINDOW,))
        self.db.execute("DELETE FROM approval WHERE state!='pending' AND created_at<?", (moment - 7 * 86400,))
        self.db.execute("DELETE FROM execution WHERE rowid NOT IN (SELECT rowid FROM execution ORDER BY at DESC, rowid DESC LIMIT 200)")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Api(400, "invalid json")
        if admin:
            if (method, path) == ("GET", "/v1/google-client"):
                return {"client_id": (self.google_client() or {}).get("client_id")}
            if (method, path) == ("PUT", "/v1/google-client"):
                return self.put_google_client(body)
            if (method, path) == ("POST", "/v1/connections/gmail/exchange"):
                return self.gmail_exchange(body)
            match = re.fullmatch(r"/v1/connections/(google_calendar|github|gmail)(/disconnect|/settings)?", path)
            if match and (method, match[2]) == ("PUT", None) and match[1] != "gmail":  # Gmail tokens only ever come from Google
                return self.put_connection(match[1], body)
            if match and (method, match[2]) == ("POST", "/disconnect"):
                return self.disconnect(match[1])
            if match and (method, match[2]) == ("POST", "/settings"):
                return self.settings(match[1], body)
            if (method, path) == ("GET", "/v1/state"):
                return self.state()
            match = re.fullmatch(r"/v1/approvals/([0-9a-f]{32})", path)
            if match and method == "POST":
                return self.decide(match[1], body)
        else:  # the agent side: ask and look, nothing else
            if (method, path) == ("GET", "/capabilities"):
                return self.state(agent=True)
            if (method, path) == ("POST", "/op"):
                return self.op(body)
            if (method, path) == ("POST", "/git-token"):
                return self.git_token(body)
            match = re.fullmatch(r"/op/([0-9a-f]{32})", path)
            if match and method == "GET":
                return self.op_status(match[1])
        raise Api(404, "not found")


def make_handler(vault, admin):
    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # a stalled client cannot hold a thread open
        server_version, sys_version = "squire-vault", ""

        def log_message(self, *args):  # the default logs raw request lines
            return

        def locked(self, raw):
            with vault.lock:
                try:
                    return vault.route(admin, self.command, self.path, raw, self.headers)
                finally:
                    vault.save()

        def handle_request(self):
            status, answer = 500, {"error": "internal error"}
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_BODY:
                    raise Api(413, "body too large")
                raw = self.rfile.read(length)
                if admin:
                    result = self.locked(raw)
                else:
                    # Only the agent's own tools belong here: a web page the agent browses could
                    # otherwise POST to loopback (no JSON content type without a CORS preflight)
                    # or read it through DNS rebinding (wrong Host).
                    port = self.server.server_address[1]
                    if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                        raise Api(403, "forbidden")
                    if self.command == "POST" and self.headers.get("Content-Type") != "application/json":
                        raise Api(415, "json required")
                    if not vault.agent_slots.acquire(blocking=False):
                        raise Api(429, "busy")
                    try:
                        with vault.agent_turn:
                            result = self.locked(raw)
                    finally:
                        vault.agent_slots.release()
                # Only now is it a success: a failed save (full disk) must not read as "saved".
                status, answer = 200, result
            except Api as exc:
                status, answer = exc.status, {"error": exc.reason}
            except ValueError:
                status, answer = 400, {"error": "bad request"}
            except Exception as exc:  # the type only: a message could quote a request or a header
                log(f"internal error: {type(exc).__name__}")
            log(f"{'admin' if admin else 'agent'} {self.command} {re.sub(r'[^A-Za-z0-9_/.-]', '?', self.path[:80])} {status}")
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = handle_request

    return Handler


class _DualStack(ThreadingHTTPServer):
    # Railway's private network reaches services over IPv6; this accepts IPv4 too.
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def serve(vault, admin_port, agent_port):
    """Bind both listeners -> [admin server, agent server]; the caller runs them."""
    return [_DualStack(("::", admin_port), make_handler(vault, True)),
            ThreadingHTTPServer(("127.0.0.1", agent_port), make_handler(vault, False))]


def main(env=os.environ):
    if env.get("SQUIRE_RUNTIME_KIND") != "dm":
        log("connections exist only for private (dm) runtimes; not starting")
        return 0
    os.umask(0o077)
    path = env.get("SQUIRE_VAULT_DIR", "/opt/data/.squire-vault")
    ports = int(env.get("SQUIRE_VAULT_ADMIN_PORT", "8081")), int(env.get("SQUIRE_VAULT_AGENT_PORT", "8082"))
    if os.geteuid() == 0:
        # Started by s6 as root. Bind FIRST, so nothing below can fail and leave the
        # ports free for the agent's user to listen on; then drop for good.
        user = pwd.getpwnam("squire-vault")
        servers = serve(None, *ports)
        fd = prepare_state_dir(path, user.pw_uid, user.pw_gid)
        os.fchdir(fd)
        os.close(fd)
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)
        vault = Vault(env)
        for server, admin in zip(servers, (True, False)):
            server.RequestHandlerClass = make_handler(vault, admin)
    else:
        open_state_dir(path)
        servers = serve(Vault(env), *ports)
    log("listening")
    threading.Thread(target=servers[0].serve_forever, daemon=True).start()
    servers[1].serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
