import httpx
from pydantic import ValidationError
import pytest

from whatsapp_transport.config import Settings
from whatsapp_transport.main import create_app


async def test_recovery_credential_only_controls_owner_recovery(tmp_path, monkeypatch):
    kwargs = dict(data_dir=tmp_path, provider_account_id="pilot", broker_token="b"*32,
                  operator_token="o"*32, MESSAGING_TRANSPORT_TOKEN="m"*32, require_mount=False,
                  PILOT_WHATSAPP_NUMBER="+15555550123", messaging_url="http://messaging")
    with pytest.raises(ValidationError):
        Settings(**kwargs, recovery_token=kwargs["operator_token"])
    token = "r"*32
    app = create_app(Settings(**kwargs, recovery_token=token))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://private") as client:
        client.headers["Authorization"] = "Bearer " + kwargs["operator_token"]
        assert (await client.get("/v1/recovery/state")).status_code == 401
        assert (await client.post("/v1/recovery/start-phone")).status_code == 401
        assert (await client.get("/v1/recovery/phone-code")).status_code == 401
        client.headers["Authorization"] = "Bearer " + token
        assert (await client.get("/v1/status")).status_code == 401
        assert (await client.get("/v1/recovery/qr")).status_code == 409
        assert (await client.post("/v1/recovery/start")).status_code == 409
        assert (await client.post("/v1/recovery/start-phone")).status_code == 409
        assert (await client.get("/v1/recovery/phone-code")).status_code == 409
        assert (await client.post("/v1/recovery/resume")).status_code == 409
        assert (await client.get("/v1/recovery/state")).json()["state"] == "unavailable"
