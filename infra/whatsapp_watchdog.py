"""Founder WhatsApp watchdog. Mount persistent /data and run with --loop."""

import argparse
import json
import os
import sqlite3
import time
import uuid
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


WEEK = 7 * 24 * 3600
RECONNECT = ("On the primary phone that owns the Squire number, sign in to the private Railway service:\n"
             "https://railway.com/project/a97a9074-9f2e-495a-ba19-84594c65acbd/service/"
             "880eca27-7b70-4b62-adf8-e84e465e2bf3?environmentId=e921611e-edc6-44f6-b538-185da4bd4fa1\n"
             "Open Console, run python /data/reconnect, and follow the pairing-mode instructions. "
             "Enter the displayed code in WhatsApp on the same phone. "
             "On your Windows desktop, you can also double-click Reconnect Squire to use a QR code.")
PHONE = ("Open WhatsApp on the primary phone that owns the Squire number and use the app this week. "
         "WhatsApp can unlink companion devices after 14 days of primary-phone inactivity. "
         "This reminder runs every seven days; Squire cannot see when you last used the phone.")
MAIL = {
    "logged_out": ("Squire WhatsApp needs re-linking", "WhatsApp revoked the linked session."),
    "unavailable": ("Squire WhatsApp needs a check",
                    "Three consecutive checks could not confirm that the transport can receive and send. "
                    "The cause may be a disconnect, a paused sender, or an unreachable service."),
    "recovered": ("Squire WhatsApp transport is ready again",
                  "The transport reports that it is connected, capturing messages, and allowed to reply. "
                  "Text Squire to confirm a complete round trip."),
    "reminder": ("Weekly Squire WhatsApp phone check", PHONE),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Neither private transport credentials nor the email API key may follow redirects.
open_request = build_opener(ProxyHandler({}), NoRedirect()).open


def read_json(request):
    with open_request(request, timeout=10) as response:
        return json.loads(response.read(65536))


def probe(url, token):
    try:
        status = read_json(Request(url + "/v1/status", headers={"Authorization": "Bearer " + token}))
        if not isinstance(status, dict):
            return "unavailable"
        if status.get("logged_out") is True:
            return "logged_out"
        if (status.get("logged_out") is not False or status.get("pairing_mode") is not False
                or not all(status.get(key) is True for key in ("connected", "capture_enabled", "outbound_enabled"))
                or "capture_error" not in status or status["capture_error"]):
            return "unavailable"
        try:
            ready = read_json(Request(url + "/reply-readyz"))
        except HTTPError as exc:
            # Older deployed images expose all the flags above but lack this endpoint.
            if exc.code == 404:
                return "ready"
            raise
        return "ready" if isinstance(ready, dict) and ready.get("ready") is True else "unavailable"
    except (OSError, ValueError, HTTPException):
        return "unavailable"


def init(db, now):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS status (id INTEGER PRIMARY KEY, incident TEXT, "
                   "failures INTEGER NOT NULL, reminder_due INTEGER NOT NULL)")
        db.execute("INSERT OR IGNORE INTO status VALUES (1, NULL, 0, ?)", (now + WEEK,))
        db.execute("CREATE TABLE IF NOT EXISTS mail (id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
                   "observed_at INTEGER NOT NULL)")


def observe(db, health, now):
    # The incident transition and the intent to email must survive a restart together.
    with db:
        db.execute("BEGIN IMMEDIATE")
        incident, failures, due = db.execute("SELECT incident, failures, reminder_due FROM status WHERE id=1").fetchone()
        notice = None
        if health == "ready":
            failures = 0
            # Only re-pairing establishes that someone used the primary phone.
            if incident == "logged_out":
                due = now + WEEK
            if incident:
                incident, notice = None, "recovered"
        else:
            failures = min(failures + 1, 3)
            if health == "logged_out" and incident != "logged_out":
                incident = notice = "logged_out"
            elif failures >= 3 and not incident:
                incident = notice = "unavailable"
        notices = [notice] if notice else []
        if incident != "logged_out" and now >= due:
            notices.append("reminder")
            due = now + WEEK
        db.execute("UPDATE status SET incident=?, failures=?, reminder_due=? WHERE id=1", (incident, failures, due))
        for kind in notices:
            db.execute("INSERT INTO mail VALUES (?, ?, ?)", (uuid.uuid4().hex, kind, now))
            print("WhatsApp watchdog queued " + kind, flush=True)


def deliver(db, sender, recipient, key, recovery_link=None):
    for mail_id, kind, observed in db.execute("SELECT id, kind, observed_at FROM mail ORDER BY rowid").fetchall():
        subject, body = MAIL[kind]
        if kind in ("logged_out", "unavailable"):
            instructions = RECONNECT
            if recovery_link:
                instructions = ("Open your private recovery page and request an email passcode. "
                                "If WhatsApp needs linking, choose Show WhatsApp pairing code. "
                                "Enter that code in WhatsApp on the phone that owns the Squire number.\n"
                                + recovery_link)
            body += "\n\n" + instructions
        stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(observed))
        payload = {"from": sender, "to": [recipient], "subject": subject, "text": body + "\n\nChecked " + stamp}
        request = Request("https://api.resend.com/emails", data=json.dumps(payload).encode(),
                          headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                                   "User-Agent": "Squire-Watchdog/1", "Idempotency-Key": "squire-wa-" + mail_id})
        try:
            result = read_json(request)
            if not isinstance(result, dict) or not result.get("id"):
                raise ValueError("missing receipt")
        except (OSError, ValueError, HTTPException) as exc:
            print(f"WhatsApp watchdog email delivery failed ({getattr(exc, 'code', None) or type(exc).__name__})", flush=True)
            return False
        with db:
            db.execute("DELETE FROM mail WHERE id=?", (mail_id,))
        try:
            receipt = str(uuid.UUID(str(result["id"])))
        except ValueError:
            receipt = None
        print("WhatsApp watchdog email accepted: " + kind + (f" ({receipt})" if receipt else ""), flush=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop", action="store_true", help="check once a minute")
    args = parser.parse_args()
    env = os.environ
    url = env.get("WATCHDOG_TRANSPORT_URL", "http://wacli-transport.railway.internal:8080").rstrip("/")
    target = urlsplit(url)
    if (target.scheme != "http" or not target.hostname or not target.hostname.endswith(".railway.internal")
            or target.username is not None or target.password is not None or target.path or target.query or target.fragment):
        parser.error("WATCHDOG_TRANSPORT_URL must be a private Railway service origin")
    required = ("TRANSPORT_OPERATOR_TOKEN", "RESEND_API_KEY", "RESEND_FROM", "WATCHDOG_RECIPIENT")
    if missing := [name for name in required if not env.get(name)]:
        parser.error("missing " + ", ".join(missing))
    os.umask(0o077)
    with sqlite3.connect("/data/whatsapp-watchdog.sqlite3") as db:
        init(db, int(time.time()))
        while True:
            observe(db, probe(url, env["TRANSPORT_OPERATOR_TOKEN"]), int(time.time()))
            sent = deliver(db, env["RESEND_FROM"], env["WATCHDOG_RECIPIENT"], env["RESEND_API_KEY"],
                           env.get("WATCHDOG_RECOVERY_LINK"))
            if not args.loop:
                return 0 if sent else 1
            time.sleep(60)


if __name__ == "__main__":
    raise SystemExit(main())
