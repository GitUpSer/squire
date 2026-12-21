"""squire-github-token as a subprocess against a fake vault agent listener."""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HELPER = str(Path(__file__).resolve().parents[1] / "bin" / "squire-github-token")


@pytest.fixture
def run():
    seen, answer = [], {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            seen.append((self.path, self.headers.get("Host"), self.headers.get("Content-Type"), body))
            data = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = str(server.server_address[1])

    def call(*args, stdin="", port=port):
        # A proxy in the environment must be ignored: this is loopback only.
        env = {**os.environ, "SQUIRE_VAULT_AGENT_PORT": port, "SQUIRE_DASHBOARD_URL": "https://dash.example", "http_proxy": "http://127.0.0.1:1"}
        done = subprocess.run([sys.executable, HELPER, *args], input=stdin, capture_output=True, text=True, env=env, timeout=30)
        return done.returncode, done.stdout, done.stderr

    call.seen, call.answer, call.port = seen, answer, port
    yield call
    server.shutdown()
    server.server_close()


GITHUB = "protocol=https\nhost=github.com\npath=acme/app.git\n"


def test_plain_mode_prints_the_token(run):
    run.answer.update(status="done", token="TOKEN-1")
    assert run("acme/app") == (0, "TOKEN-1\n", "")
    assert run.seen == [("/git-token", f"127.0.0.1:{run.port}", "application/json", {"repo": "acme/app"})]
    assert run()[0] == 2 and run("a/b", "c/d")[0] == 2


def test_credential_helper_answers_for_github_only(run):
    run.answer.update(status="done", token="TOKEN-1")
    assert run("get", stdin=GITHUB) == (0, "username=x-access-token\npassword=TOKEN-1\n", "")
    # Whatever follows owner/name is not part of the repository.
    assert run("get", stdin="protocol=https\nhost=github.com\npath=acme/app/info/refs\n")[1].endswith("password=TOKEN-1\n")
    assert [call[3] for call in run.seen] == [{"repo": "acme/app"}] * 2
    for args, stdin in ((("get",), GITHUB.replace("github.com", "gitlab.com")), (("get",), GITHUB.replace("https", "http")),
                        (("get",), "protocol=https\nhost=github.com\n"), (("store",), GITHUB + "password=x\n"), (("erase",), GITHUB)):
        assert run(*args, stdin=stdin) == (0, "", "")
    assert len(run.seen) == 2  # none of those reached the vault


def test_denial_explains_what_the_owner_must_do(run):
    run.answer.update(status="denied", reason="turned_off")
    code, out, err = run("acme/app")
    assert (code, out) == (1, "") and "Edit and merge code" in err and "https://dash.example" in err and err.count("\n") == 1
    # As a credential helper: same reason, but git must be free to try its other sources.
    code, out, err = run("get", stdin=GITHUB)
    assert (code, out) == (0, "") and "Edit and merge code" in err and "acme/app" in err
    run.answer.update(reason="code_access_not_accepted")
    err = run("acme/app")[2]
    assert "accept" in err and "on GitHub" in err and "https://dash.example" in err and "Edit and merge code" not in err


def test_no_token_is_never_passed_off_as_one(run):
    run.answer.update(status="failed", result={"error": "code access unavailable"})
    assert run("acme/app")[:2] == (1, "") and run("get", stdin=GITHUB)[:2] == (0, "")
    run.answer.update(status="done", token="TOKEN\npath=evil")  # must not reach git's protocol
    assert run("get", stdin=GITHUB)[:2] == (0, "")
    code, out, err = run("acme/app", port="1")  # the vault is down
    assert (code, out) == (1, "") and "not available" in err
    assert run("get", stdin=GITHUB, port="1")[:2] == (0, "")
