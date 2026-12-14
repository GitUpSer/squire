import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import reconnect_whatsapp as recovery

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/whatsapp-transport/src"))
from whatsapp_transport.ledger import Ledger


EXPECTED = recovery.number_hash("+1 555 555 0123")


def write_value(path, value):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE device (phone TEXT)")
        db.execute("INSERT INTO device VALUES (?)", (value,))


def read_value(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT phone FROM device").fetchone()[0]


@pytest.fixture
def transport(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "as_transport_user", lambda: None)
    monkeypatch.setattr(recovery, "DATA", tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("TRANSPORT_OUTBOUND_ENABLED", "true")
    ledger = Ledger(tmp_path / "transport.sqlite3")
    ledger.initialize(8, False)
    ledger.put("logged_out", True)
    ledger.put("capture_enabled", True)
    ledger.put("store_id", "previous_store")
    store = tmp_path / "wacli"
    store.mkdir()
    (store / "SESSION_REVOKED").write_text("expired")
    write_value(store / "session.db", "old")
    (store / "wacli.db").write_bytes(b"existing conversations")
    state = dict(pairing_mode=False, connected=False, capture_error=None)
    paired = {"number": "15555550123"}

    def operator(path, payload=None):
        if payload:
            assert path == "/v1/operator/control" and payload["generation"] == 8
            ledger.control(**payload)
        return state | {k: ledger.get(k) for k in ("logged_out", "outbound_enabled", "generation", "capture_enabled")}

    def cli(args, **kwargs):
        target = Path(args[args.index("--store") + 1])
        if "status" in args:
            data = {"authenticated": True, "phone": read_value(target / "session.db")}
        elif "messages" in args:
            data = {"store_id": "previous_store"}
        else:
            assert target != store
            paired["phone_argument"] = args[args.index("--phone") + 1] if "--phone" in args else None
            write_value(target / "session.db", paired["number"])
            (target / "wacli.db").write_text("new bootstrap history")
            data = {}
        return SimpleNamespace(stdout=json.dumps({"data": data}))

    monkeypatch.setattr(recovery, "operator", operator)
    monkeypatch.setattr(subprocess, "run", cli)
    return state, paired, ledger, store


def test_wrong_scan_preserves_history_and_original_credentials(transport):
    state, paired, ledger, store = transport
    recovery.remote("begin", EXPECTED)
    state["pairing_mode"] = True
    paired["number"] = "15555550000"
    with pytest.raises(recovery.RecoveryError, match="does not match"):
        recovery.remote("pair", EXPECTED)
    assert ledger.get(recovery.RECOVERY)["phase"] == "pair"
    assert ledger.get("logged_out") and not ledger.get("outbound_enabled")
    assert read_value(store / "session.db") == "old"
    assert (store / "wacli.db").read_bytes() == b"existing conversations"
    assert (store / "SESSION_REVOKED").exists()


@pytest.mark.parametrize("action", ["pair", "pair-phone"])
def test_resume_after_pairing_without_second_scan(transport, monkeypatch, action):
    state, paired, ledger, store = transport
    recovery.remote("begin", EXPECTED)
    state["pairing_mode"] = True
    monkeypatch.setattr(recovery.getpass, "getpass", lambda _: "+1 (555) 555-0123")
    recovery.remote(action, EXPECTED)
    assert paired["phone_argument"] == ("15555550123" if action == "pair-phone" else None)
    assert recovery.remote("state", "")["phase"] == "installing"
    recovery.remote("install", EXPECTED)
    assert recovery.remote("state", EXPECTED)["phase"] == "installed"
    assert not ledger.get("outbound_enabled")
    assert not (store / "SESSION_REVOKED").exists()
    assert read_value(store / "session.db") == paired["number"]
    assert (store / "wacli.db").read_bytes() == b"existing conversations"
    with pytest.raises(recovery.RecoveryError, match="healthy"):
        recovery.remote("resume", EXPECTED)
    state.update(pairing_mode=False, connected=True)
    ledger.put("store_id", "other_store")
    with pytest.raises(recovery.RecoveryError, match="store identity"):
        recovery.remote("resume", EXPECTED)
    assert not ledger.get("outbound_enabled")
    ledger.put("store_id", "previous_store")
    state["capabilities"] = {"automatic_recovery_resume": True}
    assert recovery.remote("state", EXPECTED)["automatic_recovery_resume"]
    with pytest.raises(recovery.RecoveryError, match="transport manages"):
        recovery.remote("resume", EXPECTED)
    assert not ledger.get("outbound_enabled")
    state.pop("capabilities")
    recovery.remote("resume", EXPECTED)
    assert ledger.get("outbound_enabled") and ledger.get(recovery.RECOVERY) is None


def test_phone_code_requested_only_for_squires_number(transport, monkeypatch):
    state, paired, ledger, _ = transport
    recovery.remote("begin", EXPECTED)
    state["pairing_mode"] = True
    monkeypatch.setattr(recovery.getpass, "getpass", lambda _: "+15555550000")
    with pytest.raises(recovery.RecoveryError, match="does not match") as error:
        recovery.remote("pair-phone", EXPECTED)
    assert "1555" not in str(error.value)
    assert "phone_argument" not in paired
    assert ledger.get(recovery.RECOVERY)["phase"] == "pair"


def test_pinned_generation_and_deliberate_pause(transport, monkeypatch):
    state, _, ledger, _ = transport
    state["connected"] = True
    with pytest.raises(recovery.RecoveryError, match="confirmed logout"):
        recovery.remote("begin", EXPECTED)
    state["connected"] = False
    monkeypatch.setenv("TRANSPORT_OUTBOUND_ENABLED", "false")
    with pytest.raises(recovery.RecoveryError, match="paused"):
        recovery.remote("begin", EXPECTED)
    monkeypatch.setenv("TRANSPORT_OUTBOUND_ENABLED", "true")
    recovery.remote("begin", EXPECTED)
    ledger.put("generation", 9)
    with pytest.raises(recovery.RecoveryError, match="generation changed"):
        recovery.remote("state", EXPECTED)


def test_noninteractive_status_does_not_mutate(transport, monkeypatch):
    state, _, ledger, _ = transport
    original = ledger.path.read_bytes()
    monkeypatch.setattr(Ledger, "__init__", lambda *args: pytest.fail("status opened a writable ledger"))
    assert recovery.remote("state", "")["logged_out"]
    assert ledger.path.read_bytes() == original


def test_local_already_healthy_has_no_mutations(monkeypatch):
    calls = []
    def invoke(action, expected="", service=None):
        calls.append(action)
        if action == "number":
            return EXPECTED
        return {"phase": None, "connected": True, "logged_out": False, "capture_enabled": True,
                "outbound_enabled": True, "capture_error": False}
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(recovery, "invoke", invoke)
    recovery.reconnect()
    assert calls == ["number", "state"]


@pytest.mark.parametrize("automatic", [True, False])
def test_desktop_waits_for_automatic_restore_or_confirms_legacy(automatic, monkeypatch):
    installed = {"phase": "installed", "automatic_recovery_resume": automatic, "connected": True,
                 "pairing_mode": False, "logged_out": False, "capture_enabled": True,
                 "outbound_enabled": False, "capture_error": False}
    states = [installed, installed]
    if automatic:
        states.append({**installed, "phase": None, "outbound_enabled": True})
    calls = []
    def invoke(action, expected="", service=None):
        calls.append(action)
        if action == "number":
            return EXPECTED
        if action == "state":
            return states.pop(0)
        assert action == "resume" and not automatic
    def confirm(_):
        assert not automatic
        return "y"
    monkeypatch.setattr(recovery, "invoke", invoke)
    monkeypatch.setattr(recovery.time, "sleep", lambda _: None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", confirm)
    recovery.reconnect()
    assert not states and (("resume" in calls) == (not automatic))


def test_remote_command_executes_only_selected_action(monkeypatch):
    monkeypatch.setenv("PILOT_WHATSAPP_NUMBER", "+1 555 555 0123")
    import shlex
    command = shlex.split(recovery.remote_command("number", ""))
    command[0] = sys.executable
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == EXPECTED
