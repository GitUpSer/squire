#!/usr/bin/env python3
"""Recover the existing Squire WhatsApp number from a private operator terminal."""
import base64
import contextlib
import fcntl
import getpass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
import zlib


PROJECT = "a97a9074-9f2e-495a-ba19-84594c65acbd"
ENVIRONMENT = "e921611e-edc6-44f6-b538-185da4bd4fa1"
TRANSPORT = "880eca27-7b70-4b62-adf8-e84e465e2bf3"
CONTROL = "e6f51482-3db5-423f-8d76-3a1db48c0641"
RECOVERY = "founder_reconnect"
DATA = Path("/data")
PAIR_ACTIONS = ("pair", "pair-phone")


class RecoveryError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


def normalized_number(number):
    digits = re.sub(r"[\s()+.-]", "", number)
    require(re.fullmatch(r"[1-9][0-9]{6,14}", digits), "Squire's configured number could not be verified.")
    return digits


def number_hash(number):
    return hashlib.sha256(normalized_number(number).encode()).hexdigest()


def operator(path, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", int(os.getenv("PORT", "8080")), timeout=8)
    try:
        conn.request("GET" if payload is None else "POST", path,
                     body=None if payload is None else json.dumps(payload),
                     headers={"Authorization": "Bearer " + os.environ["TRANSPORT_OPERATOR_TOKEN"],
                              "Content-Type": "application/json"})
        response = conn.getresponse()
        require(response.status == 200, "The private transport check failed.")
        return json.loads(response.read())
    finally:
        conn.close()


def verified_session(store, expected):
    result = subprocess.run(["wacli", "--store", str(store), "--read-only", "--json", "auth", "status"],
                            capture_output=True, timeout=20, check=True)
    status = json.loads(result.stdout)["data"]
    require(status.get("authenticated") is True and number_hash(status.get("phone", "")) == expected,
            "The paired device does not match Squire's configured number.")


def install_session(source, destination):
    # SQLite's backup transaction replaces only the session database and handles WAL sidecars.
    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        with contextlib.closing(sqlite3.connect(destination, timeout=5)) as dest:
            src.backup(dest)


def as_transport_user():
    require(DATA.is_mount() and DATA.stat().st_uid == 10001, "Expected the production transport volume.")
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(10001)
        os.setuid(10001)
    os.umask(0o077)


def remote(action, expected):
    if action == "number":
        return number_hash(os.environ.get("PILOT_WHATSAPP_NUMBER", ""))
    as_transport_user()
    state = operator("/v1/status")
    ticket = {"account": expected, "generation": state["generation"]}
    database = DATA / "transport.sqlite3"
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT value FROM metadata WHERE key=?", (RECOVERY,)).fetchone()
    recovery = json.loads(row[0]) if row else None
    if recovery and expected:
        require(recovery["ticket"] == ticket, "Account or generation changed. Owner review required.")
    if recovery:
        require(recovery["phase"] in ("pair", "installing", "installed"), "Unknown reconnect state.")
    if action == "state":
        return {k: bool(state[k]) for k in ("pairing_mode", "logged_out", "connected",
                                              "capture_enabled", "outbound_enabled", "capture_error")} | {
            "phase": recovery["phase"] if recovery else None,
            "automatic_recovery_resume": state.get("capabilities", {}).get("automatic_recovery_resume") is True,
        }
    from whatsapp_transport.ledger import Ledger
    ledger = Ledger(database)
    require(os.environ.get("TRANSPORT_OUTBOUND_ENABLED", "").lower() == "true" and state["capture_enabled"],
            "Transport is configured for paused operation. Owner review required.")
    if action == "begin":
        require(not state["pairing_mode"] and not state["connected"] and state["logged_out"]
                and not state["outbound_enabled"] and type(ticket["generation"]) is int,
                "Recovery requires a confirmed logout on the existing active capture store.")
        ledger.put(RECOVERY, {"ticket": ticket, "phase": "pair"})
        return True

    require(recovery, "No matching reconnect in progress.")
    store = DATA / "wacli"
    staged_session = DATA / ".founder-reconnect-session.db"
    if action in (*PAIR_ACTIONS, "install"):
        require(state["pairing_mode"] and not state["outbound_enabled"],
                "Pairing requires the original paused transport.")
        with (DATA / "transport.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if action in PAIR_ACTIONS:
                require(ledger.get(RECOVERY) == {"ticket": ticket, "phase": "pair"}, "Pairing already advanced.")
                require(sys.stdin.isatty() and sys.stdout.isatty(), "Open a private interactive terminal to pair.")
                # Bootstrap may import chat history. Verify in isolation and promote credentials alone.
                with tempfile.TemporaryDirectory(dir=DATA, prefix="pair-") as temporary:
                    staged = Path(temporary)
                    command = ["wacli", "--store", temporary, "auth", "--history-days", "1",
                               "--history-max-per-chat", "10", "--idle-exit", "5s"]
                    if action == "pair-phone":
                        with warnings.catch_warnings():
                            warnings.simplefilter("error", getpass.GetPassWarning)
                            phone = normalized_number(getpass.getpass("Squire’s WhatsApp number, with country code: "))
                        require(number_hash(phone) == expected, "That number does not match Squire's configured number.")
                        command.extend(["--phone", phone])
                    subprocess.run(command, check=True, timeout=240)
                    verified_session(staged, expected)
                    install_session(staged / "session.db", staged / "verified.db")
                    os.replace(staged / "verified.db", staged_session)
                    ledger.put(RECOVERY, {"ticket": ticket, "phase": "installing"})
                return True
            require(ledger.get(RECOVERY) == {"ticket": ticket, "phase": "installing"},
                    "There is no verified device to install.")
            install_session(staged_session, store / "session.db")
            (store / "SESSION_REVOKED").unlink(missing_ok=True)
            verified_session(store, expected)
            with ledger.connection() as db:
                ledger._put(db, "outbound_enabled", False)
                ledger._put(db, "logged_out", False)
                ledger._put(db, RECOVERY, {"ticket": ticket, "phase": "installed"})
            staged_session.unlink()
        return True

    require(action == "resume" and recovery["phase"] == "installed" and not state["pairing_mode"]
            and state["connected"] and not state["logged_out"] and not state["capture_error"],
            "Sync and capture must be healthy before enabling replies.")
    require(not state.get("capabilities", {}).get("automatic_recovery_resume"),
            "The transport manages verified restoration on this deployment.")
    verified_session(store, expected)
    checkpoint = subprocess.run(["wacli", "--store", str(store), "--read-only", "--json",
                                 "messages", "changes", "--checkpoint"], check=True, capture_output=True, timeout=20)
    store_id = json.loads(checkpoint.stdout)["data"]["store_id"]
    require(store_id and store_id == ledger.get("store_id"), "Capture store identity changed. Replies remain paused.")
    if not state["outbound_enabled"]:
        operator("/v1/operator/control", {"generation": ticket["generation"], "outbound_enabled": True})
    state = operator("/v1/status")
    require(state["generation"] == ticket["generation"] and state["connected"] and not state["logged_out"]
            and state["capture_enabled"] and not state["capture_error"] and state["outbound_enabled"],
            "Replies did not become ready.")
    ledger.put(RECOVERY, None)
    return True


def scope(service):
    return ["--project", PROJECT, "--environment", ENVIRONMENT, "--service", service]


def run(args, timeout=30):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=timeout).stdout


def remote_command(action, expected):
    # Ship this small helper for the current SSH session; no production image update is required.
    source = base64.b64encode(zlib.compress(Path(__file__).read_bytes(), 9)).decode()
    loader = f"import zlib,base64;exec(zlib.decompress(base64.b64decode('{source}')))"
    return shlex.join(["python", "-c", loader, "--remote", action, expected])


def invoke(action, expected="", service=TRANSPORT):
    output = run(["railway", "ssh", *scope(service), remote_command(action, expected)])
    result = json.loads(output.strip().splitlines()[-1])
    if isinstance(result, dict) and "reconnect_error" in result:
        raise RecoveryError(result["reconnect_error"])
    return result


def private_pair(expected, phone):
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "sshconfig"
        config.touch(mode=0o600)
        run(["railway", "ssh", "config", *scope(TRANSPORT),
             "--alias", "squire-reconnect", "--path", str(config)])
        # OpenSSH explicitly requests a remote PTY even with a command; pairing output is never captured.
        action = "pair-phone" if phone else "pair"
        subprocess.run(["ssh", "-F", str(config), "-tt", "squire-reconnect", remote_command(action, expected)],
                       timeout=300, check=True)


def pairing_mode(enabled):
    run(["railway", "variable", "set", *scope(TRANSPORT),
         "TRANSPORT_PAIRING_MODE=" + str(enabled).lower()], timeout=90)


def wait_for(expected, predicate):
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        try:
            state = invoke("state", expected)
            if predicate(state):
                return state
        except (subprocess.SubprocessError, ValueError, IndexError):
            pass  # SSH can briefly disappear while the mounted service changes deployment.
        except RecoveryError as exc:
            if str(exc) != "The private transport check failed.":
                raise
        time.sleep(4)
    raise RecoveryError("Transport is still changing or unavailable. Run the command again to resume.")


def reconnect(phone=False):
    require(sys.stdin.isatty() and sys.stdout.isatty(), "Run this command in your private terminal.")
    expected = invoke("number", service=CONTROL)
    state = invoke("state", expected)
    if not state["phase"]:
        if state["connected"] and not state["logged_out"]:
            require(state["outbound_enabled"] and state["capture_enabled"] and not state["capture_error"],
                    "WhatsApp is connected but replies are paused or capture is impaired. Pairing would not fix it.")
            print("WhatsApp is connected and replies are enabled.")
            return
        invoke("begin", expected)
        state["phase"] = "pair"
    if state["phase"] == "pair":
        if not state["pairing_mode"]:
            print("Opening pairing mode on the existing Squire number…", flush=True)
            pairing_mode(True)
            wait_for(expected, lambda s: s["pairing_mode"] and s["phase"] == "pair")
        prompt = "choose Link with phone number instead and enter the code" if phone else "scan the QR"
        print(f"On Squire’s primary phone, open WhatsApp → Linked devices → Link a device, then {prompt}.",
              flush=True)
        private_pair(expected, phone)
        state = invoke("state", expected)
    if state["phase"] == "installing":
        invoke("install", expected)
        state = invoke("state", expected)
    require(state["phase"] == "installed", "Pairing did not finish. Run this command again.")
    if state["pairing_mode"]:
        print("Number verified. Restoring sync on the existing message store…", flush=True)
        pairing_mode(False)
    state = wait_for(expected, lambda s: not s["pairing_mode"] and s["connected"] and not s["logged_out"]
                     and s["capture_enabled"] and not s["capture_error"]
                     and ((not s["phase"] and s["outbound_enabled"])
                          or (s["phase"] == "installed" and not s["automatic_recovery_resume"])))
    if state["phase"] == "installed":
        # Older transports still require the owner to release eligible queued replies.
        require(input("Enable replies from this number, including eligible queued replies? [y/N] ").lower() == "y",
                "Replies remain paused. Run again to enable them.")
        invoke("resume", expected)
    print("WhatsApp is connected and replies are enabled. Text Squire to verify the round trip.")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "--remote":
            try:
                print(json.dumps(remote(*sys.argv[2:])))
            except RecoveryError as exc:
                if sys.argv[2] in PAIR_ACTIONS:
                    raise
                print(json.dumps({"reconnect_error": str(exc)}))
        elif sys.argv[1:] == ["--status"]:
            print(json.dumps(invoke("state"), sort_keys=True))
        elif sys.argv[1:] in ([], ["--phone"]):
            reconnect(phone=bool(sys.argv[1:]))
        else:
            raise RecoveryError("Run: python3 infra/reconnect_whatsapp.py [--phone | --status]")
    except RecoveryError as exc:
        sys.exit(str(exc))
    except (OSError, EOFError, getpass.GetPassWarning, subprocess.SubprocessError, sqlite3.Error, ValueError,
            KeyError, IndexError, KeyboardInterrupt):
        sys.exit("Reconnect stopped. Re-run the command in your private terminal. Check Railway login/SSH access if it persists.")
