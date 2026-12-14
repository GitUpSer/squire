import json
import sqlite3
from urllib.error import HTTPError

import pytest

import whatsapp_watchdog as watch


def test_alerts_once_per_incident_across_restarts_and_reminds_weekly(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        watch.init(db, 0)
        for minute, status in enumerate(["ready", "unavailable", "ready", "unavailable", "unavailable", "unavailable"]):
            watch.observe(db, status, minute * 60)
        assert db.execute("SELECT kind FROM mail").fetchall() == [("unavailable",)]
    with sqlite3.connect(path) as db:
        watch.init(db, 360)
        watch.observe(db, "logged_out", 360)
        watch.observe(db, "unavailable", 420)
        watch.observe(db, "logged_out", 480)
        watch.observe(db, "ready", 540)
        watch.observe(db, "ready", 600)
        watch.observe(db, "ready", 540 + watch.WEEK)
        watch.observe(db, "ready", 541 + watch.WEEK)
        assert db.execute("SELECT kind FROM mail ORDER BY rowid").fetchall() == [
            ("unavailable",), ("logged_out",), ("recovered",), ("reminder",)]


def test_transient_outages_do_not_postpone_phone_reminder():
    db = sqlite3.connect(":memory:")
    watch.init(db, 0)
    for minute, status in enumerate(["unavailable", "unavailable", "unavailable", "ready",
                                     "unavailable", "unavailable", "unavailable"]):
        watch.observe(db, status, minute * 60)
    watch.observe(db, "unavailable", watch.WEEK)
    watch.observe(db, "ready", watch.WEEK + 60)
    watch.observe(db, "ready", watch.WEEK * 2)
    notices = db.execute("SELECT kind, observed_at FROM mail WHERE kind='reminder' ORDER BY rowid").fetchall()
    assert notices == [("reminder", watch.WEEK), ("reminder", watch.WEEK * 2)]


def test_initial_logout_notifies_immediately_and_delivery_reuses_idempotency_key(monkeypatch, capsys):
    db = sqlite3.connect(":memory:")
    watch.init(db, 0)
    watch.observe(db, "logged_out", 0)
    watch.observe(db, "logged_out", watch.WEEK)
    attempts = []
    def resend(req):
        assert req.full_url == "https://api.resend.com/emails"
        attempts.append((req.get_header("Idempotency-key"), req.data))
        assert watch.RECONNECT in json.loads(req.data)["text"]
        if len(attempts) == 1:
            raise TimeoutError()
        return {"id": "62fec0f6-a698-46a3-8e38-de945c411a71"}
    monkeypatch.setattr(watch, "read_json", resend)
    assert not watch.deliver(db, "sender", "recipient", "key")
    assert watch.deliver(db, "sender", "recipient", "key")
    assert watch.deliver(db, "sender", "recipient", "key")
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert "accepted: logged_out (62fec0f6-a698-46a3-8e38-de945c411a71)" in capsys.readouterr().out


def test_private_link_only_in_outage_emails(monkeypatch, capsys):
    db = sqlite3.connect(":memory:")
    watch.init(db, 0)
    for index, kind in enumerate(watch.MAIL):
        db.execute("INSERT INTO mail VALUES (?, ?, ?)", (str(index), kind, index))
    link = "https://recovery.example.test/#private-bookmark"
    bodies = {}
    def resend(req):
        message = json.loads(req.data)
        bodies[message["subject"]] = message["text"]
        return {"id": "receipt"}
    monkeypatch.setattr(watch, "read_json", resend)
    assert watch.deliver(db, "sender", "recipient", "key", link)
    for kind, (subject, _) in watch.MAIL.items():
        assert (link in bodies[subject]) == (kind in ("logged_out", "unavailable"))
        assert ("Show WhatsApp pairing code" in bodies[subject]) == (link in bodies[subject])
        assert watch.RECONNECT not in bodies[subject]
    assert link not in capsys.readouterr().out


@pytest.mark.parametrize(("status", "reply", "expected"), [
    ({"logged_out": True}, None, "logged_out"), ({"outbound_enabled": False}, None, "unavailable"),
    ({"connected": False}, None, "unavailable"), ({"capture_error": "failed"}, None, "unavailable"),
    ({}, 503, "unavailable"), ({}, 404, "ready"), ({}, {"ready": True}, "ready"),
    ({}, {"ready": False}, "unavailable"), (None, None, "unavailable"),
])
def test_probe(monkeypatch, status, reply, expected):
    def request(req):
        if req.full_url.endswith("/v1/status"):
            assert req.get_header("Authorization") == "Bearer credential"
            if status is None:
                raise TimeoutError()
            return dict({"logged_out": False, "pairing_mode": False, "connected": True,
                         "capture_enabled": True, "capture_error": None, "outbound_enabled": True}, **status)
        assert reply is not None and not req.has_header("Authorization")
        if isinstance(reply, int):
            raise HTTPError(req.full_url, reply, "unavailable", {}, None)
        return reply
    monkeypatch.setattr(watch, "read_json", request)
    assert watch.probe("http://transport.railway.internal:8080", "credential") == expected
