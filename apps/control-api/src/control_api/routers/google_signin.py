"""Sign in to the dashboard with a Google account, instead of an emailed code.

Google is asked only who the person is ("openid email"). Nothing it returns is stored,
and this gives the agent no access to anything: connections are separate.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from sqlmodel import Session

from control_api.config import get_settings
from control_api.db import get_session
from control_api.pilot_security import check_origin, limit
from control_api.routers.connections import GOOGLE_TOKEN_URL, as_json, credentials, id_claims, provider_call, redirect_uri
from control_api.routers.pilot import Strict, may_sign_in, open_session

router = APIRouter(prefix="/v1/auth/google", tags=["pilot"])
# Ties the round trip to the browser that began it, so nobody can be signed in to someone
# else's account with a planted link. There is no session yet, and nothing worth a table.
COOKIE = "squire_google_signin"


class Complete(Strict):
    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=256)
    invitation: str = Field(default="", max_length=128)
    claim: str = Field(default="", max_length=128)


def app() -> tuple[str, str]:
    pair = credentials("google_calendar")  # Squire's own Google app, the one Calendar uses
    if not pair:
        raise HTTPException(503, "Google sign-in is not available. Use an email code instead.")
    return pair


@router.post("/start")
def start(request: Request, response: Response, session: Session = Depends(get_session)):
    check_origin(request)
    limit(session, "google-signin-ip:" + (request.client.host if request.client else "unknown"), 200)
    client_id, _ = app()
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    response.set_cookie(COOKIE, f"{state}.{verifier}", httponly=True, secure=get_settings().pilot_cookie_secure,
                        samesite="strict", max_age=600, path="/")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return {"authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri(), "state": state, "response_type": "code",
        "scope": "openid email", "prompt": "select_account", "code_challenge": challenge, "code_challenge_method": "S256"})}


@router.post("/complete")
def complete(body: Complete, request: Request, response: Response, session: Session = Depends(get_session)):
    check_origin(request)
    limit(session, "google-signin-ip:" + (request.client.host if request.client else "unknown"), 200)
    client_id, client_secret = app()
    state, _, verifier = request.cookies.get(COOKIE, "").partition(".")
    if not verifier or not hmac.compare_digest(state.encode(), body.state.encode()):
        raise HTTPException(400, "This Google sign-in has expired. Try again.")
    response.delete_cookie(COOKIE, path="/")
    answer = provider_call("POST", GOOGLE_TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret, "code": body.code, "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code", "code_verifier": verifier})
    claims = id_claims(as_json(answer)) if answer.status_code < 400 else {}
    if claims.get("aud") != client_id or not isinstance(claims.get("email"), str):
        raise HTTPException(409, "Google did not finish the sign-in. Try again, or use an email code.")
    email = claims["email"].strip().lower()
    # Google vouches for the CURRENT owner only of Gmail and Workspace addresses. A Google account made
    # with any other address was checked once, maybe years ago, so that address still needs a code.
    if claims.get("email_verified") is not True or not (email.endswith("@gmail.com") or claims.get("hd")):
        raise HTTPException(409, f"Google cannot confirm {email} for us. Sign in with an email code instead.")
    if not may_sign_in(session, email, body.invitation, body.claim):
        raise HTTPException(403, f"There is no Squire account for {email}. Choose the Google account you signed up with, or use an email code.")
    return open_session(session, response, email)
