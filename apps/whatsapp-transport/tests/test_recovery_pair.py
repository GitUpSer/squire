import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "infra"))
from whatsapp_transport.ledger import Ledger
from whatsapp_transport.recovery_pair import RecoveryPair, RecoveryPairError


PHONE = "15555550123"
QR = "https://wa.me/settings/linked_devices#synthetic,noise,identity,secret,1"


def session(directory, phone=None):
    with sqlite3.connect(directory / "session.db") as db:
        if phone is not None:
            db.execute("CREATE TABLE device (phone TEXT)")
            db.execute("INSERT INTO device VALUES (?)", (phone,))
        return db.execute("SELECT phone FROM device").fetchone()[0]


@pytest.fixture
def pair(tmp_path, monkeypatch):
    store = tmp_path / "wacli"
    store.mkdir()
    session(store, "revoked")
    (store / "SESSION_REVOKED").touch()
    (store / "wacli.db").write_bytes(b"original-history")
    settings = SimpleNamespace(data_dir=tmp_path, store_dir=store, outbound_enabled=True,
                               sync_enabled=True, pairing_mode=False, wacli_binary="wacli")
    ledger = Ledger(tmp_path / "ledger.sqlite")
    ledger.initialize(3, True)
    ledger.put("logged_out", True)
    ledger.put("outbound_enabled", False)
    ledger.put("capture_enabled", True)
    ledger.put("store_id", "original")
    ledger.put("checkpoint", "last-commit")
    supervisor = SimpleNamespace(owner=object(), lock=asyncio.Lock(), stopping=False, connected=False,
                                 stop_process=AsyncMock(), follow=AsyncMock(), task=None,
                                 cli=SimpleNamespace(run=AsyncMock(return_value={"store_id": "original"})))
    capture = SimpleNamespace(lock=asyncio.Lock(), error=None, remote_checkpoint=AsyncMock(return_value="last-commit"))
    controller = RecoveryPair(settings, supervisor, capture, ledger, PHONE)
    def verify(directory, expected):
        if controller.recovery.number_hash(session(directory)) != expected:
            raise ValueError("private provider value")
    monkeypatch.setattr(controller.recovery, "verified_session", verify)
    return controller


async def test_does_not_replace_healthy_or_other_recovery(pair):
    pair.supervisor.connected = True
    with pytest.raises(RecoveryPairError):
        await pair.start()
    pair.supervisor.connected = False
    pair._set_phase("pair")  # desktop workflow in progress
    with pytest.raises(RecoveryPairError):
        await pair.start()
    pair.supervisor.stop_process.assert_not_called()
    assert pair.status()["state"] == "unavailable"


@pytest.mark.parametrize("method", ["qr", "phone"])
async def test_wrong_owner_preserves_history_and_session(pair, monkeypatch, caplog, method):
    async def authenticate(directory):
        session(directory, "15555559999")
    monkeypatch.setattr(pair, "_authenticate", authenticate)
    await pair.start(method)
    await pair.task
    assert pair.status() == {"state": "failed", "has_qr": False}
    assert session(pair.settings.store_dir) == "revoked" and not pair.ledger.get("outbound_enabled")
    assert (pair.settings.store_dir / "SESSION_REVOKED").exists()
    assert "15555559999" not in caplog.text


async def test_verified_scan_automatically_resumes_after_connection_and_matching_checkpoint(pair, monkeypatch):
    monkeypatch.setattr("whatsapp_transport.recovery_pair.RESUME_RETRY_SECONDS", .01)
    async def authenticate(directory):
        session(directory, PHONE)
    monkeypatch.setattr(pair, "_authenticate", authenticate)
    assert (await pair.start())["state"] == "pairing"
    await pair.start()  # double click
    await pair.task
    assert session(pair.settings.store_dir) == PHONE
    assert (pair.settings.store_dir / "wacli.db").read_bytes() == b"original-history"
    assert not (pair.settings.store_dir / "SESSION_REVOKED").exists()
    assert not pair.ledger.get("logged_out") and not pair.ledger.get("outbound_enabled")
    assert pair.status()["state"] == "reconnecting"
    with pytest.raises(RecoveryPairError):
        await pair.resume()
    pair.supervisor.cli.run.return_value = {"store_id": "other"}
    pair.supervisor.connected = True
    with pytest.raises(RecoveryPairError):
        await pair.resume()
    assert not pair.ledger.get("outbound_enabled")
    pair.supervisor.cli.run.return_value = {"store_id": "original"}
    pair.capture.remote_checkpoint.return_value = "different-commit"
    with pytest.raises(RecoveryPairError):
        await pair.resume()
    assert not pair.ledger.get("outbound_enabled")
    pair.capture.remote_checkpoint.return_value = "last-commit"
    await asyncio.wait_for(pair.resume_task, 2)
    assert pair.status()["state"] == "healthy"
    assert pair.ledger.get("outbound_enabled") and not pair.ledger.get(pair.recovery.RECOVERY)


async def test_retries_interrupted_install_without_rescanning(pair, monkeypatch, tmp_path):
    staged = tmp_path / "staged"
    staged.mkdir()
    session(staged, PHONE)
    pair.recovery.install_session(staged / "session.db", pair.stage)
    pair._set_phase("web_installing")
    monkeypatch.setattr(pair, "_authenticate", Mock(side_effect=AssertionError("unnecessary rescan")))
    await pair.start()
    await pair.task
    assert pair._phase() == "installed" and session(pair.settings.store_dir) == PHONE
    await pair.close()


@pytest.mark.parametrize("pause", [None, "before_logout", "during_verify", "no_ticket", "config", "other_generation"])
async def test_resume_after_restart_respects_pauses_and_fence(pair, pause):
    with sqlite3.connect(pair.settings.store_dir / "session.db") as db:
        db.execute("UPDATE device SET phone=?", (PHONE,))
    if pause == "before_logout":
        pair.ledger.control(generation=3, outbound_enabled=False)
        pair.ledger.mark_logged_out()
    pair.ledger.put("logged_out", False)
    if pause != "no_ticket":
        pair._set_phase("installed")
    if pause == "config":
        pair.ledger.initialize(3, False)
    pair.ledger.initialize(4 if pause == "other_generation" else 3, True)
    pair.supervisor.connected = True
    if pause == "during_verify":
        async def pause_in_flight(store_id):
            pair.ledger.control(generation=3, outbound_enabled=False)
            return "last-commit"
        pair.capture.remote_checkpoint.side_effect = pause_in_flight
    pair.schedule_resume()
    if pair.resume_task:
        await asyncio.wait_for(pair.resume_task, 7)
    assert pair.ledger.get("outbound_enabled") == (pause is None)
    if pause == "during_verify":
        assert pair.ledger.get("operator_paused")


async def test_generation_change_during_scan_keeps_original_session(pair, monkeypatch):
    async def authenticate(directory):
        pair.ledger.control(generation=4, outbound_enabled=False)
        session(directory, PHONE)
    monkeypatch.setattr(pair, "_authenticate", authenticate)
    await pair.start()
    await pair.task
    assert session(pair.settings.store_dir) == "revoked"
    assert not pair.ledger.get("outbound_enabled")


async def test_qr_is_private_ephemeral_and_cancellation_stops_process(pair, tmp_path, caplog):
    executable = tmp_path / "fake-wacli"
    rotate = tmp_path / "rotate"
    second = QR.replace("synthetic", "rotated")
    first_event = json.dumps({"event": "qr_code", "data": {"code": QR}})
    second_event = json.dumps({"event": "qr_code", "data": {"code": second}})
    executable.write_text(
        f"#!{sys.executable}\nimport os,sys,time\nprint({first_event!r}, file=sys.stderr, flush=True)\n"
        f"while not os.path.exists({str(rotate)!r}): time.sleep(.01)\n"
        f"print({second_event!r}, file=sys.stderr, flush=True)\ntime.sleep(60)\n")
    executable.chmod(0o700)
    pair.settings.wacli_binary = str(executable)
    await pair.start()
    async with asyncio.timeout(5):
        while pair.qr() is None:
            await asyncio.sleep(.01)
    assert pair.qr() == QR and QR not in str(pair.status()) and QR not in caplog.text
    rotate.touch()
    async with asyncio.timeout(5):
        while pair.qr() != second:
            await asyncio.sleep(.01)
    pair.expiry = time.monotonic() - 1
    assert pair.qr() is None
    await pair.close()
    assert pair.task.done() and pair.code is None and session(pair.settings.store_dir) == "revoked"


@pytest.mark.parametrize("phone,code,valid", [
    (PHONE, "ABCD-1234", True), ("15555550999", "1234-5678", False), (PHONE, "00?O-1111", False),
])
async def test_phone_event_bound_to_owner_and_single_attempt(pair, tmp_path, caplog, phone, code, valid):
    executable = tmp_path / "fake-wacli"
    event = json.dumps({"event": "pair_code", "data": {"phone": phone, "code": code}})
    executable.write_text(
        f"#!{sys.executable}\nimport sys,time\n"
        f"assert '--events' in sys.argv and sys.argv[sys.argv.index('--phone')+1] == {PHONE!r}\n"
        f"print({event!r}, file=sys.stderr, flush=True)\ntime.sleep(60)\n")
    executable.chmod(0o700)
    pair.settings.wacli_binary = str(executable)
    await pair.start("phone")
    task = pair.task
    await pair.start("phone")
    assert pair.task is task
    with pytest.raises(RecoveryPairError):
        await pair.start("qr")
    if valid:
        async with asyncio.timeout(5):
            while not pair.phone_code():
                await asyncio.sleep(.01)
        assert pair.phone_code() == code
        assert pair.status() == {"state": "pairing", "method": "phone", "has_phone_code": True, "has_qr": False}
        assert pair.qr() is None and code not in str(pair.status())
        pair.expiry = time.monotonic() - 1
        assert pair.phone_code() is None
        await pair.close()
    else:
        async with asyncio.timeout(5):
            await pair.task
        assert pair.status()["state"] == "failed" and pair.phone_code() is None
    assert code not in caplog.text and phone not in caplog.text
    assert session(pair.settings.store_dir) == "revoked"
    with pytest.raises(RecoveryPairError, match="Wait a minute"):
        await pair.start("phone")
