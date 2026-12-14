import base64
import hashlib
import io
import re
from types import SimpleNamespace

import httpx
import pytest
import segno

from recovery_auth import RecoveryAuth
from server import CHALLENGE, SESSION, create_app


ORIGIN = "https://recover.example.org"
BACKEND = "http://wacli-transport.railway.internal:8080"
LINK = "test-private-fragment-" * 3
BEARER = "private-recovery-only-" * 3
QR = "test-qr-from-whatsapp,synthetic-device-id"
PHONE_CODE = "1ABC-9XYZ"
HEADERS = {"Origin": ORIGIN, "Content-Type": "application/json", "X-Squire-Recovery": "1"}
pytestmark = pytest.mark.asyncio


@pytest.fixture
def site(tmp_path, monkeypatch):
    auth = RecoveryAuth(tmp_path / "auth.db", recipient="owner@example.org", sender="squire@example.org", api_key="test")
    codes = []
    monkeypatch.setattr(auth, "_email", codes.append)
    upstream = SimpleNamespace(calls=[], state="logged_out", method="qr", error=None, malformed=None)

    def handle(request):
        assert str(request.url).startswith(BACKEND + "/v1/recovery/")
        assert request.headers["authorization"] == "Bearer " + BEARER
        assert "cookie" not in request.headers and "x-recovery-link" not in request.headers
        path = request.url.path
        upstream.calls.append((request.method, path))
        if upstream.error:
            return httpx.Response(upstream.error, json={"error": "sensitive transport detail"})
        if upstream.malformed is not None:
            return httpx.Response(200, json=upstream.malformed)
        if path.endswith("/state"):
            return httpx.Response(200, json={"state": upstream.state, "method": upstream.method,
                                             "has_qr": upstream.method == "qr" and upstream.state == "pairing",
                                             "has_phone_code": upstream.method == "phone" and upstream.state == "pairing",
                                             "private_detail": "test private data"})
        if path.endswith("/qr"):
            return httpx.Response(200, json={"qr": QR if upstream.state == "pairing" else None})
        if path.endswith("/phone-code"):
            return httpx.Response(200, json={"code": PHONE_CODE if upstream.method == "phone" else None})
        if path.endswith("/start"):
            upstream.state = "pairing"
        if path.endswith("/start-phone"):
            assert request.method == "POST" and not request.content and not request.url.query
            upstream.state, upstream.method = "pairing", "phone"
        return httpx.Response(204)

    app = create_app(auth, ORIGIN, LINK, BACKEND, BEARER, transport=httpx.MockTransport(handle))
    return SimpleNamespace(browser=lambda: httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app)),
                           codes=codes, backend=upstream, auth=auth)


async def request_code(browser):
    return await browser.post("/api/code", headers={**HEADERS, "X-Recovery-Link": LINK}, json={})


async def unlock(site, browser):
    issued = await request_code(browser)
    assert issued.status_code == 204 and CHALLENGE in browser.cookies
    verified = await browser.post("/api/verify", headers=HEADERS, json={"code": site.codes[-1]})
    assert verified.status_code == 204 and SESSION in browser.cookies
    return verified


async def test_signed_out_boundaries_and_static_page(site):
    async with site.browser() as browser:
        home = await browser.get("/")
        assert home.status_code == 200 and home.headers["referrer-policy"] == "no-referrer"
        assert home.headers["x-frame-options"] == "DENY" and "no-store" in home.headers["cache-control"]
        assert all(secret not in home.text for secret in (LINK, BEARER, QR, "owner@example.org"))
        for tag in ("script", "style"):
            block, = re.findall(rf"<{tag}>(.*?)</{tag}>", home.text, re.S)
            digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
            assert f"'sha256-{digest}'" in home.headers["content-security-policy"]
        assert (await browser.get("/api/status")).json() == {"state": "signed_out"}
        assert (await browser.get("/api/qr")).status_code == 401
        assert (await browser.get("/api/phone-code")).status_code == 401
        for action in ("pair", "pair-phone", "resume"):
            assert (await browser.post("/api/" + action, headers=HEADERS, json={})).status_code == 401
        for path in ("/v1/status", "/v1/recovery/qr", "/docs", "/openapi.json"):
            assert (await browser.get(path)).status_code == 404
        assert (await browser.post("/api/code", headers=HEADERS, json={})).status_code == 403
        assert (await browser.get("/", headers={"Host": "other.example.org"})).status_code == 404
    assert site.codes == [] and site.backend.calls == []


async def test_phone_pairing_code_is_owner_only_and_returned_only_by_code_route(site):
    async with site.browser() as browser, site.browser() as other:
        await unlock(site, browser)
        assert (await browser.get("/api/phone-code")).status_code == 409
        assert (await browser.post("/api/pair-phone", headers=HEADERS, json={})).status_code == 204
        assert (await browser.get("/api/status")).json() == {"state": "pairing_phone", "phone_code_available": True}
        code = await browser.get("/api/phone-code")
        assert code.json() == {"code": PHONE_CODE} and "no-store" in code.headers["cache-control"]
        assert (await other.get("/api/phone-code")).status_code == 401
        for invalid in (None, 12345678, "NOT-A-CODE", "1ABC-9XYZ\n", "0000-OOOO"):
            site.backend.malformed = {"code": invalid}
            response = await browser.get("/api/phone-code")
            assert response.status_code == 409 and response.json() == {"detail": "No current WhatsApp pairing code."}
        await browser.post("/api/logout", headers=HEADERS, json={})
        assert (await browser.get("/api/phone-code")).status_code == 401


async def test_browser_binding_qr_rotation_and_logout(site):
    async with site.browser() as browser, site.browser() as other:
        issued = await request_code(browser)
        pending = issued.headers["set-cookie"].lower()
        assert all(attr in pending for attr in ("httponly", "secure", "samesite=strict", "path=/", "max-age=600"))
        code, = site.codes
        assert (await other.post("/api/verify", headers=HEADERS, json={"code": code})).status_code == 401
        assert (await browser.post("/api/verify", headers=HEADERS, json={"code": code})).status_code == 204
        assert CHALLENGE not in browser.cookies
        assert (await browser.get("/api/status")).json() == {"state": "revoked", "qr_available": False}
        assert (await browser.get("/api/qr")).status_code == 409
        assert (await browser.post("/api/pair", headers=HEADERS, json={})).status_code == 204
        assert (await browser.get("/api/status")).json() == {"state": "pairing", "qr_available": True}
        image = await browser.get("/api/qr")
        expected = io.BytesIO()
        segno.make_qr(QR, error="m").save(expected, kind="svg", scale=6, light="white", dark="black")
        assert image.content == expected.getvalue()
        assert image.headers["content-type"].startswith("image/svg+xml") and "no-store" in image.headers["cache-control"]
        assert QR.encode() not in image.content and (await other.get("/api/qr")).status_code == 401
        site.backend.state = "failed"
        assert (await browser.get("/api/status")).json()["state"] == "revoked"
        site.backend.state = "resuming"
        assert (await browser.get("/api/status")).json()["state"] == "resuming"
        site.backend.state = "healthy"
        assert (await browser.get("/api/status")).json()["state"] == "ready"
        site.backend.state = "resume_required"
        assert (await browser.get("/api/status")).json()["state"] == "awaiting_resume"
        assert (await browser.post("/api/resume", headers=HEADERS, json={})).status_code == 204
        session = browser.cookies[SESSION]
        assert (await browser.post("/api/logout", headers=HEADERS, json={})).status_code == 204
        assert not site.auth.authenticated(session) and (await browser.get("/api/qr")).status_code == 401


async def test_origin_request_shape_and_sanitized_upstream_failures(site):
    async with site.browser() as browser:
        verified = await unlock(site, browser)
        session_cookie, = [h for h in verified.headers.get_list("set-cookie") if h.startswith(SESSION + "=")]
        assert all(attr in session_cookie.lower() for attr in ("httponly", "secure", "samesite=strict", "max-age=900"))
        assert (await browser.post("/api/verify", headers=HEADERS, content=b"X" * 257)).status_code == 413
        for headers in ({"Origin": "https://other.example.org", "X-Squire-Recovery": "1"},
                        {"Origin": ORIGIN}, {**HEADERS, "Content-Type": "text/plain"}):
            assert (await browser.post("/api/pair", headers=headers, json={})).status_code == 403
            assert (await browser.post("/api/pair-phone", headers=headers, json={})).status_code == 403
        assert not site.backend.calls
        for private_status, public_status in ((409, 409), (401, 503), (500, 503), (302, 503)):
            site.backend.error = private_status
            response = await browser.get("/api/qr")
            assert response.status_code == public_status
            assert "sensitive transport detail" not in response.text
        site.backend.error, site.backend.malformed = None, []
        assert (await browser.get("/api/status")).status_code == 503
