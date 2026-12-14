"""Recover a revoked founder device without interrupting a healthy WhatsApp connection."""
import asyncio
import contextlib
import json
import os
import re
import signal
import sqlite3
import tempfile
import time
from pathlib import Path


PHONE_CODE = re.compile(r"[1-9A-HJ-NP-TV-Z]{4}-[1-9A-HJ-NP-TV-Z]{4}")
RESUME_RETRY_SECONDS = 5


class RecoveryPairError(Exception):
    """Safe for the owner-facing UI."""


def require(condition, message):
    if not condition:
        raise RecoveryPairError(message)


class RecoveryPair:
    def __init__(self, settings, supervisor, capture, ledger, expected_phone):
        # Bundled alongside the transport by the recovery deployment.
        import reconnect_whatsapp as recovery
        self.recovery = recovery
        self.phone = recovery.normalized_number(expected_phone)
        self.expected = recovery.number_hash(self.phone)
        self.settings, self.supervisor, self.capture, self.ledger = settings, supervisor, capture, ledger
        self.stage = settings.data_dir / ".founder-web-recovery-session.db"
        self.task = None
        self.resume_task = None
        self.failed = False
        self.method = "qr"
        self.code = None
        self.expiry = 0

    def _current_code(self, method):
        if time.monotonic() >= self.expiry:
            self.code = None
        return self.code if self.method == method else None

    def qr(self):
        return self._current_code("qr")

    def phone_code(self):
        return self._current_code("phone")

    def _ticket(self):
        return {"account": self.expected, "generation": self.ledger.get("generation")}

    def _phase(self):
        record = self.ledger.get(self.recovery.RECOVERY)
        if record is None:
            return None
        return record.get("phase") if record.get("ticket") == self._ticket() else "conflict"

    def _set_phase(self, phase):
        self.ledger.put(self.recovery.RECOVERY, {"ticket": self._ticket(), "phase": phase})

    def _configured(self):
        return (self.settings.outbound_enabled and self.settings.sync_enabled and not self.settings.pairing_mode
                and not self.supervisor.stopping and self.supervisor.owner is not None
                and self.ledger.get("capture_enabled") is True and type(self.ledger.get("generation")) is int)

    def _revoked(self):
        return (self.ledger.get("logged_out") is True and not self.supervisor.connected
                and self.ledger.get("outbound_enabled") is False)

    def status(self):
        phase = self._phase()
        if self.task and not self.task.done():
            state = "pairing"
        elif not self._configured() or phase not in (None, "installed", "web_pair", "web_installing"):
            state = "unavailable"
        elif self._revoked():
            state = "failed" if self.failed else "logged_out"
        elif phase == "installed" and not self.ledger.get("logged_out") and not self.ledger.get("outbound_enabled"):
            if self.ledger.get("operator_paused"):
                state = "unavailable"
            else:
                state = "resuming" if self.supervisor.connected and not self.capture.error else "reconnecting"
        elif (self.supervisor.connected and self.ledger.get("outbound_enabled")
              and not self.ledger.get("logged_out") and not self.capture.error):
            state = "healthy"
        else:
            state = "unavailable"
        result = {"state": state, "has_qr": bool(self.qr())}
        if state == "pairing" and self.method == "phone":
            result.update(method="phone", has_phone_code=bool(self.phone_code()))
        return result

    async def start(self, method="qr"):
        require(method in ("qr", "phone"), "Unknown pairing method.")
        async with self.supervisor.lock:
            if self.task and not self.task.done():
                require(self.method == method, "Another pairing attempt is in progress.")
                return self.status()
            phase = self._phase()
            require(self._configured() and self._revoked() and phase in (None, "installed", "web_pair", "web_installing"),
                    "Pairing is only available for a confirmed logout on the configured account.")
            ticket = self._ticket()
            # The transport backup excludes the temporary session snapshot.
            if phase != "web_installing" or not self.stage.is_file():
                if method == "phone":
                    # Each request can push a notification to the owner, even when authentication fails.
                    now = time.time()
                    require(now >= self.ledger.get("founder_phone_retry_after", 0), "Wait a minute before requesting another code.")
                    self.ledger.put("founder_phone_retry_after", now + 60)
                self._set_phase("web_pair")
            self.failed = False
            self.method = method
            self.task = asyncio.create_task(self._recover(ticket))
        return self.status()

    async def _authenticate(self, directory):
        phone_args = ["--phone", self.phone] if self.method == "phone" else []
        proc = await asyncio.create_subprocess_exec(
            self.settings.wacli_binary, "--store", str(directory), "--events", "auth", *phone_args,
            "--history-days", "1", "--history-max-per-chat", "10", "--idle-exit", "5s",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=65536)
        try:
            async with asyncio.timeout(180):
                lifetime = 59  # The first QR lasts 60 seconds, subsequent QRs last 20.
                while line := await proc.stderr.readline():
                    try:
                        message = json.loads(line)
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if not isinstance(message, dict):
                        continue
                    event = message.get("event")
                    data = message.get("data") or {}
                    if event == "connected":
                        self.code = None
                    elif event == "warning" and data.get("code") == "auth_connect_retry":
                        self.code = None
                        # A new phone notification requires an explicit request from the owner.
                        require(self.method != "phone", "Request another pairing code.")
                        lifetime = 59
                    elif self.method == "phone" and event == "pair_code":
                        value = data.get("code")
                        require(data.get("phone") == self.phone and isinstance(value, str) and PHONE_CODE.fullmatch(value),
                                "The CLI returned an invalid pairing code.")
                        self.code = value
                        # The pinned client's websocket permits at most ~160 seconds.
                        self.expiry = time.monotonic() + 150
                    elif self.method == "qr" and event == "qr_code":
                        value = data.get("code")
                        require(isinstance(value, str) and value.startswith("https://wa.me/settings/linked_devices#")
                                and value.count(",") == 4 and len(value) <= 2048 and all("!" <= ch <= "~" for ch in value),
                                "The CLI returned an invalid QR.")
                        self.code = value
                        self.expiry = time.monotonic() + lifetime
                        lifetime = 19
                require(await proc.wait() == 0, "Pairing did not finish.")
        finally:
            self.code = None
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await asyncio.wait_for(proc.wait(), 5)

    def _validate_install(self, ticket, phase):
        require(self._configured() and self._revoked() and self._phase() == phase and self._ticket() == ticket,
                "Transport settings changed. Pairing stopped.")

    async def _recover(self, ticket):
        try:
            if self._phase() != "web_installing":
                # Pair outside the production store: even a scan from a different account can import history.
                with tempfile.TemporaryDirectory(prefix="squire-qr-") as name:
                    directory = Path(name)
                    await self._authenticate(directory)
                    await asyncio.to_thread(self.recovery.verified_session, directory, self.expected)
                    async with self.supervisor.lock:
                        self._validate_install(ticket, "web_pair")
                        self.recovery.install_session(directory / "session.db", self.stage)
                        self._set_phase("web_installing")

            # Retention and backup take these locks in the same order. Freeze the sync owner before
            # touching credentials; the production message database and checkpoint stay in place.
            async with self.supervisor.lock, self.capture.lock:
                self._validate_install(ticket, "web_installing")
                previous = self.supervisor.task
                if previous and not previous.done():
                    previous.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await previous
                await self.supervisor.stop_process()
                self.recovery.install_session(self.stage, self.settings.store_dir / "session.db")
                (self.settings.store_dir / "SESSION_REVOKED").unlink(missing_ok=True)
                await asyncio.to_thread(self.recovery.verified_session, self.settings.store_dir, self.expected)
                with self.ledger.connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    self._validate_install(ticket, "web_installing")
                    self.ledger._put(db, "outbound_enabled", False)
                    self.ledger._put(db, "logged_out", False)
                    self.ledger._put(db, self.recovery.RECOVERY, {"ticket": ticket, "phase": "installed"})
                self.supervisor.task = asyncio.create_task(self.supervisor.follow())
                self.schedule_resume()
                self.stage.unlink(missing_ok=True)
        except Exception:
            # Provider/subprocess exceptions may contain private account details.
            self.failed = True
        finally:
            self.code = None

    def schedule_resume(self):
        if self._phase() == "installed" and (not self.resume_task or self.resume_task.done()):
            self.resume_task = asyncio.create_task(self._resume_when_connected())

    async def _resume_when_connected(self):
        while True:
            try:
                state = self.status()["state"]
                if state == "resuming":
                    await self.resume()
                    return
                if state not in ("pairing", "reconnecting"):
                    return
            except (RecoveryPairError, sqlite3.OperationalError):
                pass  # The CLI or the capture store can still be starting.
            await asyncio.sleep(RESUME_RETRY_SECONDS)

    async def resume(self):
        async with self.supervisor.lock, self.capture.lock:
            status = self.status()
            if status["state"] == "healthy":
                return status
            require(status["state"] == "resuming",
                    "Wait for the verified device to connect before enabling replies.")
            ticket = self._ticket()
            try:
                await asyncio.to_thread(self.recovery.verified_session, self.settings.store_dir, self.expected)
                checkpoint = await self.supervisor.cli.run("messages", "changes", "--checkpoint", readonly=True)
                store_id = self.ledger.get("store_id")
                require(store_id and checkpoint["store_id"] == store_id, "The capture store has changed.")
                committed = await self.capture.remote_checkpoint(store_id)
                require(committed and committed == self.ledger.get("checkpoint"), "Capture checkpoint is unconfirmed.")
            except Exception:
                raise RecoveryPairError("The device and capture store could not be verified.") from None
            with self.ledger.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                require(self.status()["state"] == "resuming" and ticket == self._ticket()
                        and store_id == self.ledger.get("store_id") and committed == self.ledger.get("checkpoint"),
                        "Transport state changed.")
                self.ledger._put(db, "outbound_enabled", True)
                self.ledger._put(db, self.recovery.RECOVERY, None)
            self.stage.unlink(missing_ok=True)
        return self.status()

    async def close(self):
        for task in (self.task, self.resume_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self.code = None
