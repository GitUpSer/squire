"""Single-owner passcodes and short-lived recovery sessions."""
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx


CHALLENGE_TTL = 600
SESSION_TTL = 900
ISSUE_COOLDOWN = 60
ISSUE_WINDOW = 3600
MAX_REQUESTS = 5
MAX_ATTEMPTS = 5
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class AuthError(Exception):
    def __init__(self, status: int, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _token_digest(token: str | None) -> bytes | None:
    if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
        return None
    return hashlib.sha256(token.encode("ascii")).digest()


class RecoveryAuth:
    def __init__(self, path: Path, *, recipient: str, sender: str, api_key: str):
        if not recipient or not sender or not api_key:
            raise ValueError("Recovery email is not configured.")
        self.path = path
        self.recipient = recipient
        self.sender = sender
        self.api_key = api_key
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS challenges (
                    tag BLOB PRIMARY KEY, proof BLOB, created INTEGER NOT NULL, attempts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (tag BLOB PRIMARY KEY, expires INTEGER NOT NULL);
            """)

    def _email(self, code: str) -> None:
        response = httpx.post(
            "https://api.resend.com/emails", trust_env=False, follow_redirects=False, timeout=8,
            headers={"Authorization": "Bearer " + self.api_key},
            json={"from": self.sender, "to": [self.recipient], "subject": "Your Squire recovery passcode",
                  "text": f"Enter {code} on the Squire recovery page you opened. It expires in 10 minutes. "
                          "If you did not request a code, you can ignore this email."},
        )
        if response.status_code != 200 or not response.json().get("id"):
            raise ValueError("Email was not accepted.")

    def issue(self) -> str:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            db.execute("DELETE FROM challenges WHERE created<=?", (now - ISSUE_WINDOW,))
            db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
            count, oldest, newest = db.execute(
                "SELECT count(*), min(created), max(created) FROM challenges"
            ).fetchone()
            if count:
                retry_at = newest + ISSUE_COOLDOWN
                if count >= MAX_REQUESTS:
                    retry_at = max(retry_at, oldest + ISSUE_WINDOW)
                if retry_at > now:
                    raise AuthError(429, "Please wait before requesting another passcode.", retry_at - now)
            challenge = secrets.token_urlsafe(32)
            code = f"{secrets.randbelow(100_000_000):08d}"
            tag = _token_digest(challenge)
            # A database copy alone cannot be used to guess the short code offline.
            proof = hmac.digest(challenge.encode("ascii"), code.encode("ascii"), "sha256")
            db.execute("INSERT INTO challenges VALUES (?, ?, ?, 0)", (tag, proof, now))
        try:
            self._email(code)
        except (httpx.HTTPError, ValueError, AttributeError):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE challenges SET proof=NULL WHERE tag=?", (tag,))
            raise AuthError(503, "Passcode delivery is unavailable. Please try again later.") from None
        return challenge

    def verify(self, challenge: str | None, code: str) -> str:
        tag = _token_digest(challenge)
        if tag is not None:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                now = int(time.time())
                row = db.execute(
                    "SELECT proof FROM challenges WHERE tag=? AND created>? AND attempts<? AND proof IS NOT NULL",
                    (tag, now - CHALLENGE_TTL, MAX_ATTEMPTS),
                ).fetchone()
                if row:
                    if isinstance(code, str) and re.fullmatch(r"[0-9]{8}", code):
                        candidate = hmac.digest(challenge.encode("ascii"), code.encode("ascii"), "sha256")
                        if hmac.compare_digest(candidate, row[0]):
                            session = secrets.token_urlsafe(32)
                            db.execute("UPDATE challenges SET proof=NULL WHERE tag=?", (tag,))
                            db.execute("INSERT INTO sessions VALUES (?,?)", (_token_digest(session), now + SESSION_TTL))
                            return session
                    db.execute("UPDATE challenges SET attempts=attempts+1 WHERE tag=?", (tag,))
        # The transaction above must commit a failed attempt before reporting failure.
        raise AuthError(401, "The passcode is incorrect or expired.")

    def authenticated(self, token: str | None) -> bool:
        tag = _token_digest(token)
        if tag is None:
            return False
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM sessions WHERE tag=? AND expires>?", (tag, int(time.time()))).fetchone() is not None

    def revoke(self, token: str | None) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM sessions WHERE tag=?", (_token_digest(token),))
