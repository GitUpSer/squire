import concurrent.futures
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

import recovery_auth
from recovery_auth import AuthError, RecoveryAuth


@pytest.fixture
def setup(tmp_path, monkeypatch):
    clock = [100_000]
    monkeypatch.setattr(recovery_auth.time, "time", lambda: clock[0])
    path = tmp_path / "recovery.db"
    settings = dict(recipient="owner@example.org", sender="alerts@example.org", api_key="test-key")
    auth = RecoveryAuth(path, **settings)
    codes = []
    monkeypatch.setattr(auth, "_email", codes.append)
    return auth, clock, codes, settings


def test_cookie_binding_ttl_and_durable_logout(setup):
    auth, clock, codes, settings = setup
    challenge = auth.issue()
    with pytest.raises(AuthError):
        auth.verify("X" * 43, codes[0])
    session = auth.verify(challenge, codes[0])
    other = RecoveryAuth(auth.path, **settings)
    assert other.authenticated(session)
    assert not other.authenticated(challenge)
    assert not other.authenticated(None)
    assert not other.authenticated("a" * 10000)
    assert not other.authenticated("意" * 43)
    with pytest.raises(AuthError):
        auth.verify(challenge, codes[0])
    with sqlite3.connect(auth.path) as db:
        dump = "\n".join(db.iterdump())
    assert challenge not in dump and session not in dump
    assert auth.path.stat().st_mode & 0o777 == 0o600
    clock[0] += recovery_auth.SESSION_TTL
    assert not other.authenticated(session)
    active = auth.verify(auth.issue(), codes[-1])
    other.revoke(active)
    assert not auth.authenticated(active)


def test_wrong_attempts_and_code_expiry(setup):
    auth, clock, codes, _ = setup
    challenge = auth.issue()
    for _ in range(recovery_auth.MAX_ATTEMPTS):
        with pytest.raises(AuthError):
            auth.verify(challenge, "invalid")
    with pytest.raises(AuthError):
        auth.verify(challenge, codes[0])
    clock[0] += recovery_auth.ISSUE_COOLDOWN
    challenge = auth.issue()
    clock[0] += recovery_auth.CHALLENGE_TTL
    with pytest.raises(AuthError):
        auth.verify(challenge, codes[-1])


def test_durable_global_request_budget(setup):
    auth, clock, codes, settings = setup
    for _ in range(recovery_auth.MAX_REQUESTS):
        auth.issue()
        with pytest.raises(AuthError) as err:
            RecoveryAuth(auth.path, **settings).issue()
        assert err.value.status == 429 and err.value.retry_after >= recovery_auth.ISSUE_COOLDOWN
        clock[0] += recovery_auth.ISSUE_COOLDOWN
    with pytest.raises(AuthError) as err:
        auth.issue()
    clock[0] += err.value.retry_after
    assert auth.issue() and len(codes) == recovery_auth.MAX_REQUESTS + 1


def test_simultaneous_requests_and_verification(setup):
    auth, _, codes, _ = setup
    def attempt(fn, *args):
        try:
            return fn(*args)
        except AuthError:
            return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        challenges = [f.result() for f in [pool.submit(attempt, auth.issue) for _ in range(6)]]
        assert len(codes) == 1
        challenge, = filter(None, challenges)
        futures = [pool.submit(attempt, auth.verify, challenge, codes[0]) for _ in range(6)]
        assert sum(bool(f.result()) for f in futures) == 1


def test_mail_uses_only_configured_recipient_without_redirects(setup, monkeypatch):
    auth, _, _, _ = setup
    req = {}
    def post(url, **kwargs):
        req.update(kwargs)
        assert url == "https://api.resend.com/emails"
        return SimpleNamespace(status_code=200, json=lambda: {"id": "receipt"})
    monkeypatch.setattr(httpx, "post", post)
    RecoveryAuth._email(auth, "12345678")
    assert req["json"]["to"] == ["owner@example.org"]
    assert "12345678" in req["json"]["text"]
    assert req["follow_redirects"] is False and req["trust_env"] is False


def test_email_failure_does_not_enable_verification_or_reset_cooldown(setup, monkeypatch):
    auth, _, _, _ = setup
    def fail(_):
        raise httpx.ReadTimeout("provider timeout")
    monkeypatch.setattr(auth, "_email", fail)
    with pytest.raises(AuthError) as err:
        auth.issue()
    assert err.value.status == 503
    with pytest.raises(AuthError) as err:
        auth.issue()
    assert err.value.status == 429
    with sqlite3.connect(auth.path) as db:
        assert db.execute("SELECT proof FROM challenges").fetchone() == (None,)
