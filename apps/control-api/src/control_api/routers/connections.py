"""Calendar, Gmail and GitHub connections for a customer's own private agent.

Customer tokens pass through this process's memory on their way to the tenant's
vault. They are never logged, never written to the database and never returned to
the browser. Squire's own app secrets never leave this service.

Gmail is different: the customer brings their own Google app ("Personal mode"), and
the vault does that sign-in itself, so Gmail tokens never pass through here. Only the
app's secret does, once, on its way from the dashboard to the vault.
"""
from __future__ import annotations

import base64
import json
import hashlib
import hmac
import secrets
import time
from datetime import timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import Field
from sqlalchemy import update
from sqlmodel import Session, select

from control_api.clients.vault import VaultClient
from control_api.config import get_settings
from control_api.db import get_session
from control_api.models import Tenant, TenantStatus, utcnow
from control_api.pilot_models import PilotOAuthAttempt, PilotRuntime
from control_api.pilot_security import COOKIE, current_account, digest, limit, require_runtime
from control_api.routers.pilot import Strict

router = APIRouter(prefix="/v1", tags=["connections"])

Provider = Literal["google_calendar", "github", "gmail"]
SquireApp = Literal["google_calendar", "github"]  # the ones that use an app of Squire's
GMAIL_ACCESS = {"read": "https://www.googleapis.com/auth/gmail.readonly", "send": "https://www.googleapis.com/auth/gmail.send"}
CALENDAR_EVENTS = "https://www.googleapis.com/auth/calendar.events"
# `openid email` only so the token response carries an id_token naming the account.
GOOGLE_SCOPES = f"openid email {CALENDAR_EVENTS} https://www.googleapis.com/auth/calendar.calendarlist.readonly"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
# The provider's way of saying "this refresh token is dead", as opposed to "Squire is misconfigured".
DEAD_REFRESH = {"invalid_grant", "bad_refresh_token"}
INVALID_STATE = "this sign-in attempt is invalid or has expired; start again from your dashboard"
Short = Annotated[str, Field(min_length=1, max_length=200)]


class Start(Strict):
    # GitHub only: begin at the app's install screen, where the customer picks the account and
    # repositories and GitHub then signs them in, instead of at a bare sign-in.
    install: bool = False
    # Gmail only: what to ask Google for. Send-only never requests access to the inbox.
    access: list[Literal["read", "send"]] = Field(default=["read", "send"], min_length=1, max_length=2)


class GoogleClient(Strict):
    """The customer's own Google app. Passed straight to their vault: never stored or logged here."""
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str = Field(min_length=1, max_length=300)


class Complete(Strict):
    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=1, max_length=256)


class ConnectionSettings(Strict):
    resources: list[Short] = Field(max_length=500)
    policies: dict[Short, Annotated[dict[Short, Literal["off", "ask", "auto"]], Field(max_length=500)]] = Field(max_length=20)


class Decision(Strict):
    decision: Literal["approve", "deny"]
    # Which of Google's own answers the owner pressed, when the vault passed on a question from Google.
    choice: str | None = Field(default=None, pattern=r"^ALLOW_[A-Z_]{1,40}$")
    question: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")  # which question that answers


class Refresh(Strict):
    provider: SquireApp
    refresh_token: str = Field(min_length=1, max_length=4096)


# What a code token may do in its one repository. The three read-only entries let the agent
# see whether tests passed before it merges; without them GitHub answers 403 for check runs,
# commit statuses and workflow runs. The GitHub App itself must hold every permission listed
# here, and each installed account must have accepted it, or GitHub refuses to mint the token.
CODE_PERMISSIONS = {"contents": "write", "pull_requests": "write", "checks": "read", "statuses": "read", "actions": "read"}


class Scoped(Strict):
    access_token: str = Field(min_length=1, max_length=4096)
    # Exactly one owner/name: the two halves go to GitHub as `target` and `repositories`.
    repository: str = Field(max_length=200, pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    mint_key: str = Field(min_length=1, max_length=200)


def own_tenant(account, session) -> Tenant:
    """The caller's own private agent, or 409. The only tenant a customer route ever addresses."""
    tenant = session.get(Tenant, account.tenant_id) if account.tenant_id else None
    runtime = session.get(PilotRuntime, account.tenant_id) if tenant else None
    # Same readiness rule as the dashboard's setup_state == "ready", plus: pilot dm runtimes only.
    if (runtime is None or runtime.kind != "dm" or not runtime.ready or account.state == "paused"
            or tenant.status not in {TenantStatus.RUNNING, TenantStatus.SLEEPING}
            or not tenant.dek_set or not tenant.internal_url):
        raise HTTPException(409, "your Squire is not ready")
    return tenant


def credentials(provider: str) -> tuple[str, str] | None:
    s = get_settings()
    pair = ((s.google_oauth_client_id, s.google_oauth_client_secret) if provider == "google_calendar"
            else (s.github_app_client_id, s.github_app_client_secret))
    return pair if all(pair) else None


def configured(provider: str) -> tuple[str, str]:
    pair = credentials(provider)
    # Without the signing key the tokens could not be delivered, so do not start a sign-in at all.
    if not pair or not get_settings().vault_signing_key:
        raise HTTPException(503, "this service is not configured")
    return pair


def redirect_uri() -> str:
    return get_settings().pilot_web_origin.rstrip("/") + "/dashboard"


def provider_call(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        with httpx.Client(timeout=15) as client:
            return client.request(method, url, **kwargs)
    except httpx.HTTPError:
        # `from None`: keep the request (which may carry a token) out of any chained traceback.
        raise HTTPException(503, "the service provider is temporarily unavailable") from None


def as_json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def id_claims(data: dict) -> dict:
    """What Google says about the person who signed in; {} if the answer has no readable id_token.

    Unverified decode is acceptable ONLY because this id_token arrived directly from
    Google's token endpoint over TLS in this same response; it never passed through a browser.
    """
    try:
        segment = data["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except (KeyError, IndexError, ValueError, AttributeError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def tokens(data: dict) -> dict:
    expires = data.get("expires_in")
    return {"access_token": data["access_token"], "refresh_token": data.get("refresh_token"),
            "expires_at": int(time.time()) + int(expires) if expires else None}


def revoke(provider: str, token: str | None) -> bool:
    """Withdraw a grant at the provider. Never raises: callers have already done their own part."""
    pair = credentials(provider)
    if not token or not (pair or provider == "gmail"):
        return False
    try:
        if provider != "github":  # Google needs only the token itself
            result = provider_call("POST", "https://oauth2.googleapis.com/revoke", data={"token": token})
        else:
            result = provider_call("DELETE", f"https://api.github.com/applications/{pair[0]}/grant", auth=pair,
                                   json={"access_token": token}, headers={"Accept": "application/vnd.github+json"})
        return result.status_code < 300
    except HTTPException:
        return False


def mint_key(runtime_id: str) -> str:
    """What a tenant's VAULT must present to mint a repository-restricted token.

    Everything in a tenant's environment, the runtime credential included, is readable by
    the agent. This value is delivered only over the signed channel to the vault, which keeps
    it in its private state, so the agent cannot call the minting endpoint itself (to trade a
    restricted token for another repository, or for a token the vault does not know about).
    Derived instead of stored: nothing to migrate, and it rotates with the signing key.
    """
    secret = base64.b64decode(get_settings().vault_signing_key)
    if not secret:  # an unset key must not become a guessable one
        raise HTTPException(503, "this service is not configured")
    return hmac.new(secret, b"squire-mint-v1:" + runtime_id.encode(), hashlib.sha256).hexdigest()


def revoke_token(token: str) -> bool:
    """Delete ONE GitHub token (a repository-restricted one), leaving the customer's grant alone. Never raises."""
    pair = credentials("github")
    if not pair:
        return False
    try:
        status = provider_call("DELETE", f"https://api.github.com/applications/{pair[0]}/token", auth=pair,
                               json={"access_token": token}, headers={"Accept": "application/vnd.github+json"}).status_code
    except HTTPException:
        return False
    # 404/422: GitHub no longer knows the token, which is the outcome we wanted.
    return status < 300 or status in {404, 422}


def revoke_restricted(answer: dict) -> bool:
    """Take `revoke_tokens` out of a vault answer and revoke each -> whether every one is now dead.

    Popped before anything else so the tokens can never be passed on to the browser.
    """
    handed_back = answer.pop("revoke_tokens", None)
    # The cap bounds how long one request can spend calling GitHub if a vault misbehaves.
    for token in handed_back[:500] if isinstance(handed_back, list) else []:
        # Stop at the first failure: during a GitHub outage each further call would only add a timeout.
        if token and isinstance(token, str) and not revoke_token(token):
            return False
    return True


@router.post("/connections/gmail/client")
def google_client(body: GoogleClient, account=Depends(current_account), session: Session = Depends(get_session)):
    tenant = own_tenant(account, session)
    limit(session, "google-client:" + account.id, 20)
    try:
        VaultClient(tenant).request("PUT", "/v1/google-client", {
            "client_id": body.client_id.strip(), "client_secret": body.client_secret.strip()})
    except HTTPException as exc:
        if exc.status_code == 422:
            raise HTTPException(422, "Those codes do not look right. Copy the Client ID and the Client secret from Google again.") from None
        raise
    return {"saved": True}


@router.post("/connections/{provider}/start")
def start(provider: Provider, body: Start, request: Request, account=Depends(current_account), session: Session = Depends(get_session)):
    tenant = own_tenant(account, session)
    tenant_id = tenant.id
    if provider == "gmail":
        client_id = VaultClient(tenant).request("GET", "/v1/google-client").get("client_id")
        if not client_id:
            raise HTTPException(409, "Set up your Google app first.")
    else:
        client_id, _ = configured(provider)
    account_id = account.id
    limit(session, "oauth-start:" + account_id, 20)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    google = provider != "github"
    # Bound to this browser session, account, tenant and provider; only digests of the state are stored.
    session.add(PilotOAuthAttempt(
        id=secrets.token_hex(12), state_digest=digest("oauth-state", state),
        session_digest=digest("session", request.cookies[COOKIE]), account_id=account_id, tenant_id=tenant_id,
        provider=provider, verifier=verifier if google else "", expires_at=utcnow() + timedelta(minutes=10)))
    session.commit()
    query = {"client_id": client_id, "redirect_uri": redirect_uri(), "state": state}
    if google:
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query.update({"response_type": "code", "access_type": "offline", "prompt": "consent",
                      "include_granted_scopes": "false", "scope": GOOGLE_SCOPES if provider == "google_calendar" else " ".join(
                          ["openid", "email", *(GMAIL_ACCESS[item] for item in dict.fromkeys(body.access))]),
                      "code_challenge": challenge, "code_challenge_method": "S256"})
        return {"authorize_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(query)}
    slug = get_settings().github_app_slug
    if body.install and slug:
        # GitHub accepts a state here but does not document returning it after the sign-in that
        # follows an install. If it comes back without it, the dashboard discards that code and
        # starts a plain sign-in.
        return {"authorize_url": f"https://github.com/apps/{slug}/installations/new?" + urlencode({"state": state})}
    return {"authorize_url": "https://github.com/login/oauth/authorize?" + urlencode(query)}


@router.post("/connections/{provider}/complete")
def complete(provider: Provider, body: Complete, request: Request, account=Depends(current_account), session: Session = Depends(get_session)):
    tenant = own_tenant(account, session)
    client_id, client_secret = ("", "") if provider == "gmail" else configured(provider)
    account_id, tenant_id = account.id, tenant.id
    limit(session, "oauth-complete:" + account_id, 30)
    state_digest = digest("oauth-state", body.state)
    # One atomic UPDATE both validates every binding and spends the state BEFORE the
    # exchange, so a state is single use even when the exchange then fails or two tabs race.
    claimed = session.execute(update(PilotOAuthAttempt).where(
        PilotOAuthAttempt.state_digest == state_digest,
        PilotOAuthAttempt.session_digest == digest("session", request.cookies[COOKIE]),
        PilotOAuthAttempt.account_id == account_id, PilotOAuthAttempt.tenant_id == tenant_id,
        PilotOAuthAttempt.provider == provider, PilotOAuthAttempt.consumed == False,  # noqa: E712
        PilotOAuthAttempt.expires_at > utcnow()).values(consumed=True))
    if not claimed.rowcount:
        session.rollback()
        raise HTTPException(400, INVALID_STATE)
    verifier = session.exec(select(PilotOAuthAttempt).where(PilotOAuthAttempt.state_digest == state_digest)).one().verifier
    session.commit()

    if provider == "gmail":
        try:
            VaultClient(tenant).request("POST", "/v1/connections/gmail/exchange", {
                "code": body.code, "code_verifier": verifier, "redirect_uri": redirect_uri()})
        except HTTPException as exc:
            if exc.status_code == 409:
                raise HTTPException(409, "Google did not finish connecting. Try again and leave the Gmail permissions ticked on Google's page. If it keeps failing, enter the Client ID and Client secret again.") from None
            raise
        return {"connected": True}
    form = {"client_id": client_id, "client_secret": client_secret, "code": body.code, "redirect_uri": redirect_uri()}
    if provider == "google_calendar":
        response = provider_call("POST", GOOGLE_TOKEN_URL, data={**form, "grant_type": "authorization_code", "code_verifier": verifier})
    else:
        response = provider_call("POST", GITHUB_TOKEN_URL, data=form, headers={"Accept": "application/json"})
    data = as_json(response)
    # GitHub reports a rejected code as 200 + {"error": ...}.
    if response.status_code >= 400 or not data.get("access_token"):
        raise HTTPException(409, "the sign-in could not be completed; try connecting again")
    scopes = str(data.get("scope") or "").replace(",", " ").split()
    if provider == "google_calendar":
        # What the customer ACTUALLY granted: Google lets them untick individual permissions.
        if CALENDAR_EVENTS not in scopes:
            raise HTTPException(409, "Calendar access was not granted. Connect again and allow Squire to see and edit events.")
        identity = id_claims(data).get("email")
        if not identity:
            raise HTTPException(409, "the sign-in could not be completed; try connecting again")
    else:
        user = provider_call("GET", "https://api.github.com/user", headers={
            "Authorization": "Bearer " + data["access_token"], "Accept": "application/vnd.github+json"})
        identity = as_json(user).get("login")
        if user.status_code >= 400 or not identity:
            raise HTTPException(409, "the sign-in could not be completed; try connecting again")
    try:
        stored = VaultClient(tenant).request("PUT", f"/v1/connections/{provider}", {
            "identity": str(identity)[:200], "scopes": scopes, **tokens(data),
            **({"mint_key": mint_key(tenant_id)} if provider == "github" else {})})
    except HTTPException:
        # The agent never received these tokens; do not leave a live grant that nothing holds.
        revoke(provider, data["access_token"])
        raise
    # Restricted tokens minted under the connection this sign-in just replaced.
    revoke_restricted(stored)
    return {"connected": True}


@router.get("/connections")
def connections(response: Response, account=Depends(current_account), session: Session = Depends(get_session)):
    response.headers["Cache-Control"] = "no-store"
    tenant = own_tenant(account, session)
    slug = get_settings().github_app_slug
    providers = {"providers": {
        "google_calendar": {"configured": bool(credentials("google_calendar"))},
        # The customer pastes redirect_uri into the Google app they create.
        "gmail": {"configured": bool(get_settings().vault_signing_key), "redirect_uri": redirect_uri()},
        "github": {"configured": bool(credentials("github")),
                   "install_url": f"https://github.com/apps/{slug}/installations/new" if slug else None}}}
    try:
        state = VaultClient(tenant).request("GET", "/v1/state")
    except HTTPException:
        # A sleeping or restarting agent is normal; the dashboard says "unavailable right now" and retries.
        return {"available": False, **providers}
    return {**state, "available": True, **providers}


@router.post("/connections/{provider}/settings")
def settings(provider: Provider, body: ConnectionSettings, account=Depends(current_account), session: Session = Depends(get_session)):
    tenant = own_tenant(account, session)
    answer = VaultClient(tenant).request("POST", f"/v1/connections/{provider}/settings", {
        **body.model_dump(), **({"mint_key": mint_key(tenant.id)} if provider == "github" else {})})
    # Code access the customer just withdrew: the vault hands back the restricted tokens to kill.
    # The vault keeps handing a token back on every save until GitHub reports it dead, so a
    # failure here is retried by the customer's next change; say so instead of a plain "Saved".
    if not revoke_restricted(answer):
        answer["revoke_failed"] = True
    return answer


@router.post("/connections/{provider}/disconnect")
def disconnect(provider: Provider, account=Depends(current_account), session: Session = Depends(get_session)):
    answer = VaultClient(own_tenant(account, session)).request("POST", f"/v1/connections/{provider}/disconnect")
    revoke_restricted(answer)  # the whole-grant revoke below is the backstop for any this misses
    token = answer.get("revoke_token")
    # Best effort: the vault has already dropped its copy, so a provider outage must not fail the disconnect.
    return {"disconnected": True, "provider_revoked": revoke(provider, token)}


# Three path segments, so it cannot shadow /connections/{provider}/<verb>; distinct from the group /approvals routes.
@router.post("/connections/approvals/{approval_id}")
def decide(body: Decision, approval_id: str = Path(pattern=r"^[A-Za-z0-9_-]{1,100}$"),
           account=Depends(current_account), session: Session = Depends(get_session)):
    try:
        return VaultClient(own_tenant(account, session)).request("POST", f"/v1/approvals/{approval_id}", body.model_dump(exclude_none=True))
    except HTTPException as exc:
        if exc.status_code in {404, 409}:
            raise HTTPException(exc.status_code, "this request was already decided, cancelled, has expired or has changed; check it on this page") from None
        raise


@router.post("/runtime/{runtime_id}/oauth/refresh")
def refresh(runtime_id: str, body: Refresh, request: Request, session: Session = Depends(get_session)):
    """Called by a tenant's vault: adds Squire's client secret so the tenant never holds it."""
    runtime = require_runtime(request, session, runtime_id)
    if runtime.kind != "dm":
        raise HTTPException(403, "groups cannot connect private services")
    pair = credentials(body.provider)
    if not pair:
        raise HTTPException(503, "this service is not configured")
    limit(session, "oauth-refresh:" + runtime_id, 120)
    form = {"client_id": pair[0], "client_secret": pair[1], "grant_type": "refresh_token", "refresh_token": body.refresh_token}
    url = GOOGLE_TOKEN_URL if body.provider == "google_calendar" else GITHUB_TOKEN_URL
    response = provider_call("POST", url, data=form, headers={"Accept": "application/json"})
    data = as_json(response)
    if data.get("error") in DEAD_REFRESH:
        raise HTTPException(409, "the provider rejected this connection; reconnect required")
    if response.status_code >= 400 or not data.get("access_token"):
        # Anything else (bad client secret, provider outage) is ours to fix, not a reason to make customers reconnect.
        raise HTTPException(503, "the service provider is temporarily unavailable")
    return tokens(data)


@router.post("/runtime/{runtime_id}/oauth/scoped")
def scoped(runtime_id: str, body: Scoped, request: Request, session: Session = Depends(get_session)):
    """Called by a tenant's vault: trade the customer's GitHub token for one confined to a single repository."""
    runtime = require_runtime(request, session, runtime_id)
    if runtime.kind != "dm":
        raise HTTPException(403, "groups cannot connect private services")
    pair = credentials("github")
    if not pair:
        raise HTTPException(503, "this service is not configured")
    # The runtime credential alone is not enough: see mint_key.
    if not hmac.compare_digest(body.mint_key.encode(), mint_key(runtime_id).encode()):
        raise HTTPException(403, "only the vault can request code access")
    limit(session, "oauth-scoped:" + runtime_id, 240)
    owner, name = body.repository.split("/")
    # The new token can do ONLY what is listed here, in this one repository; it inherits nothing
    # else from the customer's token. `workflows` is deliberately absent: the agent must not be
    # able to change CI definitions.
    response = provider_call("POST", f"https://api.github.com/applications/{pair[0]}/token/scoped", auth=pair,
                             headers={"Accept": "application/vnd.github+json"},
                             json={"access_token": body.access_token, "target": owner, "repositories": [name],
                                   "permissions": CODE_PERMISSIONS})
    token = as_json(response).get("token")
    if response.status_code < 300 and token and isinstance(token, str):
        return {"token": token}
    if response.status_code in {403, 404, 422}:
        # The vault checked its own token first, so these mean the app or its installation lacks
        # the permission or the repository. The vault reads 409 as "not granted".
        raise HTTPException(409, "GitHub has not granted code access to this repository")
    raise HTTPException(503, "the service provider is temporarily unavailable")
