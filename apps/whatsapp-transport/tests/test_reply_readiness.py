import asyncio

import httpx
import pytest

from whatsapp_transport.config import Settings
from whatsapp_transport.main import create_app


@pytest.mark.parametrize(("state", "capture_ready", "reply_ready"), [
    ("healthy", True, True),
    ("outbound_paused", True, False),
    ("logged_out", True, False),
    ("disconnected", False, False),
    ("capture_disabled", False, False),
    ("capture_error", False, False),
    ("sync_stopped", True, False),
    ("capture_stopped", True, False),
    ("pairing", False, False),
])
async def test_reply_readiness(tmp_path, monkeypatch, state, capture_ready, reply_ready):
    settings = Settings(
        data_dir=tmp_path, provider_account_id="test", broker_token="b" * 32,
        operator_token="o" * 32, MESSAGING_TRANSPORT_TOKEN="m" * 32,
        messaging_url="http://messaging", require_mount=False,
        outbound_enabled=state != "outbound_paused", pairing_mode=state == "pairing",
        retention_enabled=False,
    )
    app = create_app(settings)
    sync = app.state.supervisor
    capture = app.state.capture
    sync_exit, capture_exit = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(sync, "follow", sync_exit.wait)
    monkeypatch.setattr(capture, "follow", capture_exit.wait)
    if state == "sync_stopped":
        sync_exit.set()
    if state == "capture_stopped":
        capture_exit.set()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://transport",
    ) as client:
        await asyncio.sleep(0)  # Let stopped workers finish with their last connected state.
        sync.connected = state not in {"disconnected", "pairing"}
        capture.error = "capture_failure" if state == "capture_error" else None
        app.state.ledger.put("capture_enabled", state != "capture_disabled")
        app.state.ledger.put("logged_out", state == "logged_out")
        for route, expected in (("/readyz", capture_ready), ("/reply-readyz", reply_ready)):
            response = await client.get(route)
            assert response.status_code == (200 if expected else 503)
            assert response.json() == {"ready": expected}
