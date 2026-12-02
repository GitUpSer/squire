"""Resolve the text of a Squire message from its scoped outbound record."""
from sqlmodel import Session, select

from .crypto import open_sealed
from .models import Binding, InboxEvent, Outbox, Runtime, TenantState
from .service import eligible, now


def quoted_reply_text(db: Session, runtime: Runtime, event_id: str) -> str | None:
    binding = db.get(Binding, runtime.binding_id)
    tenant = db.get(TenantState, runtime.tenant_id)
    inbound = db.get(InboxEvent, event_id)
    current = now()
    if (not binding or not binding.active or binding.runtime_id != runtime.id
            or not tenant or not eligible(tenant)
            or not inbound or inbound.binding_id != binding.id or inbound.tenant_id != tenant.tenant_id
            or inbound.kind != "message" or inbound.state not in {"pending", "claimed", "done"}
            or not inbound.payload_enc or (inbound.expires_at is not None and inbound.expires_at <= current)):
        return None

    payload = open_sealed(inbound.payload_enc, "inbox:" + inbound.id)
    quote_id = payload.get("reply_to")
    if (not quote_id or "expires_at" not in payload or payload.get("from_me")
            or payload.get("origin") not in {"live", "replay"}
            or payload.get("timestamp", 0) < binding.activated_at):
        return None
    if db.exec(select(InboxEvent.id).where(InboxEvent.binding_id == binding.id,
            InboxEvent.provider_account_id == inbound.provider_account_id,
            InboxEvent.provider_message_id == quote_id, InboxEvent.kind == "delete")).first():
        return None

    # Use only text already sent by this runtime to this binding. Apply the
    # existing payload retention boundary even if the purge worker is delayed.
    original = db.exec(select(Outbox).where(Outbox.binding_id == binding.id,
        Outbox.binding_generation == binding.generation, Outbox.runtime_id == runtime.id,
        Outbox.tenant_id == tenant.tenant_id, Outbox.provider_message_id == quote_id,
        Outbox.state.in_(["accepted", "delivered", "read"]), Outbox.expires_at > current,
        Outbox.completed_at >= current - 86400, Outbox.created_at >= current - 7 * 86400,
        Outbox.payload_enc.is_not(None))).first()
    if not original:
        return None
    text = open_sealed(original.payload_enc, "outbox:" + original.id).get("text")
    if inbound.expires_at is not None and inbound.expires_at <= now():
        return None
    return text if isinstance(text, str) and text.strip() and original.expires_at > now() else None
