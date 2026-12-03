"""Ownership invitations for existing agents without an account link."""
from __future__ import annotations

import hmac

from sqlalchemy import update
from sqlmodel import Session, select

from control_api.config import get_settings
from control_api.models import Tenant, TenantStatus, utcnow
from control_api.pilot_models import PilotAccount, PilotCapacity, PilotEntitlement, PilotOwnershipClaim, PilotRuntime
from control_api.pilot_security import digest


def is_ownership_operator(authorization: str) -> bool:
    settings = get_settings()
    expected = settings.pilot_ownership_operator_token
    if len(expected) < 32 or expected in (
        settings.internal_api_token, settings.pilot_secret,
        settings.control_messaging_service_token, settings.messaging_service_token,
    ):
        return False
    scheme, _, token = authorization.partition(" ")
    return scheme.lower() == "bearer" and hmac.compare_digest(expected.encode(), token.encode())


def lock_capacity(session: Session) -> None:
    # Serialize ownership changes with trial reservations and founder imports.
    session.execute(update(PilotCapacity).where(PilotCapacity.id == "pilot").values(revision=PilotCapacity.revision + 1))


def tenant_can_be_claimed(session: Session, tenant_id: str) -> bool:
    tenant = select(Tenant.id).where(Tenant.id == tenant_id, Tenant.status != TenantStatus.DELETED)
    if session.exec(tenant.with_for_update()).first() is None:
        return False
    if session.exec(select(PilotAccount.id).where(PilotAccount.tenant_id == tenant_id)).first() is not None:
        return False
    runtime = session.get(PilotRuntime, tenant_id)
    if runtime and (runtime.kind != "dm" or runtime.owner_tenant_id != tenant_id or runtime.state == "deleted"):
        return False
    entitlement = session.get(PilotEntitlement, tenant_id)
    return entitlement is None or entitlement.state != "deleted"


def ownership_invitation_for(session: Session, email: str, token: str) -> PilotOwnershipClaim | None:
    if not token:
        return None
    invitation = select(PilotOwnershipClaim).join(Tenant).where(
        PilotOwnershipClaim.digest == digest("ownership-invitation", token),
        PilotOwnershipClaim.email == email,
        PilotOwnershipClaim.consumed_at.is_(None),
        PilotOwnershipClaim.expires_at > utcnow(),
        Tenant.status != TenantStatus.DELETED,
    )
    return session.exec(invitation).first()
