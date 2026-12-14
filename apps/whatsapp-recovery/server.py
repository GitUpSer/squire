"""Public owner recovery page. The only upstream capability is WhatsApp recovery."""
import base64
from contextlib import asynccontextmanager
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
import httpx
import segno
from starlette.concurrency import run_in_threadpool

from recovery_auth import AuthError, CHALLENGE_TTL, RecoveryAuth, SESSION_TTL

CHALLENGE = "__Host-squire-pending"
SESSION = "__Host-squire-owner"
STATES = {"healthy": "ready", "logged_out": "revoked", "pairing": "pairing",
          "reconnecting": "connecting", "resuming": "resuming", "resume_required": "awaiting_resume",
          "unavailable": "paused", "failed": "revoked"}


def create_app(auth, origin, link_key, backend, token, *, transport=None):
    public = urlsplit(origin)
    if public.scheme != "https" or origin != "https://" + public.netloc or not public.hostname:
        raise ValueError("Invalid recovery origin")
    private = urlsplit(backend)
    if (private.scheme != "http" or private.hostname != "wacli-transport.railway.internal"
            or private.username or private.password or private.query or private.fragment or private.path):
        raise ValueError("Invalid transport origin")
    if len(link_key) < 32 or len(token) < 32:
        raise ValueError("Missing recovery credentials")

    page = Path(__file__).with_name("recovery.html").read_text()
    def csp_hash(tag):
        content, = re.findall(rf"<{tag}>(.*?)</{tag}>", page, re.S)
        return "'sha256-" + base64.b64encode(hashlib.sha256(content.encode()).digest()).decode() + "'"

    policy = (f"default-src 'none'; script-src {csp_hash('script')}; style-src {csp_hash('style')}; "
              "img-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
    client = httpx.AsyncClient(base_url=backend, headers={"Authorization": "Bearer " + token},
                               timeout=10, follow_redirects=False, trust_env=False, transport=transport)

    @asynccontextmanager
    async def lifespan(_):
        yield
        await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def boundary(request, call_next):
        if request.headers.get("host") != public.netloc:
            response = Response(status_code=404)
        elif request.method == "POST" and (request.headers.get("origin") != origin
                or request.headers.get("x-squire-recovery") != "1"
                or request.headers.get("content-type", "").split(";")[0] != "application/json"):
            response = Response(status_code=403)
        else:
            response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store, private", "Content-Security-Policy": policy,
                                 "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                                 "X-Frame-Options": "DENY", "X-Robots-Tag": "noindex, nofollow",
                                 "Strict-Transport-Security": "max-age=31536000"})
        return response

    @app.exception_handler(AuthError)
    async def auth_error(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status,
                            headers={"Retry-After": str(exc.retry_after)} if exc.retry_after else {})

    def owner(request):
        if not auth.authenticated(request.cookies.get(SESSION)):
            raise HTTPException(401, "Sign in again.")

    async def upstream(method, action):
        try:
            result = await client.request(method, "/v1/recovery/" + action)
            if result.status_code == 409:
                raise HTTPException(409, "Recovery state changed. Check the current status.")
            result.raise_for_status()
            if method == "POST":
                return None
            value = result.json()
            if not isinstance(value, dict):
                raise ValueError("Invalid transport response")
            return value
        except (httpx.HTTPError, ValueError):
            raise HTTPException(503, "Recovery temporarily unavailable.") from None

    def cookie(response, name, value, age):
        response.set_cookie(name, value, max_age=age, path="/", secure=True, httponly=True, samesite="strict")

    @app.get("/")
    def home():
        return HTMLResponse(page)

    @app.post("/api/code")
    def issue(request: Request):
        if not hmac.compare_digest(request.headers.get("x-recovery-link", "").encode(), link_key.encode()):
            raise HTTPException(403, "Open your private link.")
        challenge = auth.issue()
        response = Response(status_code=204)
        cookie(response, CHALLENGE, challenge, CHALLENGE_TTL)
        return response

    @app.post("/api/verify")
    async def verify(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 256:
                raise HTTPException(413, "Invalid passcode.")
            body.extend(chunk)
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            raise HTTPException(400, "Invalid passcode.") from None
        if not isinstance(data, dict) or not isinstance(data.get("code"), str):
            raise HTTPException(400, "Invalid passcode.")
        session = await run_in_threadpool(auth.verify, request.cookies.get(CHALLENGE), data["code"])
        response = Response(status_code=204)
        cookie(response, CHALLENGE, "", 0)
        cookie(response, SESSION, session, SESSION_TTL)
        return response

    @app.post("/api/logout")
    def logout(request: Request):
        auth.revoke(request.cookies.get(SESSION))
        response = Response(status_code=204)
        cookie(response, SESSION, "", 0)
        cookie(response, CHALLENGE, "", 0)
        return response

    @app.get("/api/status")
    async def status(request: Request):
        if not auth.authenticated(request.cookies.get(SESSION)):
            return {"state": "signed_out"}
        value = await upstream("GET", "state")
        state = value.get("state")
        if state == "pairing" and value.get("method") == "phone":
            return {"state": "pairing_phone", "phone_code_available": value.get("has_phone_code") is True}
        return {"state": STATES.get(state, "error") if isinstance(state, str) else "error",
                "qr_available": value.get("has_qr") is True}

    @app.get("/api/phone-code")
    async def phone_code(request: Request):
        owner(request)
        code = (await upstream("GET", "phone-code")).get("code")
        if not isinstance(code, str) or not re.fullmatch(r"[1-9A-HJ-NP-TV-Z]{4}-[1-9A-HJ-NP-TV-Z]{4}", code):
            raise HTTPException(409, "No current WhatsApp pairing code.")
        return {"code": code}

    @app.get("/api/qr")
    async def qr(request: Request):
        owner(request)
        data = (await upstream("GET", "qr")).get("qr")
        if not isinstance(data, str) or not data.isascii() or not 1 <= len(data) <= 1500:
            raise HTTPException(409, "No current QR.")
        svg = io.BytesIO()
        segno.make_qr(data, error="m").save(svg, kind="svg", scale=6, light="white", dark="black")
        return Response(svg.getvalue(), media_type="image/svg+xml")

    @app.post("/api/pair")
    async def pair(request: Request):
        owner(request)
        await upstream("POST", "start")
        return Response(status_code=204)

    @app.post("/api/pair-phone")
    async def pair_phone(request: Request):
        owner(request)
        await upstream("POST", "start-phone")
        return Response(status_code=204)

    @app.post("/api/resume")
    async def resume(request: Request):
        owner(request)
        await upstream("POST", "resume")
        return Response(status_code=204)

    return app


def main():
    import uvicorn
    env = os.environ
    auth = RecoveryAuth(Path("/data/auth.sqlite3"), recipient=env["RECOVERY_EMAIL"],
                        sender=env["RESEND_FROM"], api_key=env["RESEND_API_KEY"])
    app = create_app(auth, env["RECOVERY_ORIGIN"], env["RECOVERY_LINK_KEY"],
                     env["RECOVERY_TRANSPORT_URL"], env["TRANSPORT_RECOVERY_TOKEN"])
    uvicorn.run(app, host="0.0.0.0", port=int(env.get("PORT", "8080")), access_log=False,
                proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
