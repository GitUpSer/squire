import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from whatsapp_transport.cli import Wacli
from whatsapp_transport.ledger import Conflict, Ledger
from whatsapp_transport.supervisor import Supervisor


@pytest.fixture
def supervisor(tmp_path):
    settings = SimpleNamespace(store_dir=tmp_path, wacli_binary="wacli", command_timeout=60,
                               max_db_size="2GB", send_spacing_seconds=1)
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.initialize(1, True)
    return Supervisor(settings, Wacli(settings), ledger)


async def test_transient_recovery_then_terminal_logout(supervisor, monkeypatch, caplog):
    events = iter(["warning", "connected", "stale", "connected", "stream_replaced", "connected",
                   "disconnected", "reconnecting", "connected", "logged_out", "connected"])
    states = []

    async def readline():
        states.append(supervisor.connected)
        event = next(events, None)
        if event is None:
            return b""
        return json.dumps({"event": event, "data": {"code": "undecryptable_message", "reason": "private diagnostic"}}).encode()

    proc = SimpleNamespace(stderr=SimpleNamespace(readline=readline), wait=AsyncMock(), returncode=0)
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    with caplog.at_level(logging.WARNING):
        await supervisor.follow()

    args = spawn.call_args.args
    assert args[args.index("--stale-threshold") + 1] == "90s"
    assert args[args.index("--max-reconnect") + 1] == "0"
    assert states == [False, False, True, False, True, False, True, False, False, True, False, False]
    assert caplog.text.count("WhatsApp received an undecryptable message") == 1
    spawn.assert_awaited_once()
    assert "private diagnostic" not in caplog.text
    assert caplog.text.count("WhatsApp session revoked") == 1
    assert supervisor.ledger.get("logged_out") is True
    assert supervisor.ledger.get("outbound_enabled") is False
    with pytest.raises(Conflict, match="logged_out"):
        supervisor.ledger.control(generation=1, outbound_enabled=True)


@pytest.mark.parametrize("already_marked", [False, True])
async def test_restart_after_revocation_never_dials(supervisor, monkeypatch, already_marked):
    if already_marked:
        supervisor.ledger.put("logged_out", True)
    else:
        # wacli observed revocation before Squire could read the subprocess event.
        (supervisor.settings.store_dir / "SESSION_REVOKED").touch()
    spawn = AsyncMock()
    monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)
    await supervisor.follow()
    spawn.assert_not_awaited()
    assert supervisor.ledger.get("logged_out") is True
    assert supervisor.ledger.get("outbound_enabled") is False
