"""Signed control-api -> tenant vault contract. Never log request or response bodies (tokens)."""
import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException

from control_api.config import get_settings

VAULT_PORT = 8081


def _signing_key() -> Ed25519PrivateKey:
    try:
        return Ed25519PrivateKey.from_private_bytes(base64.b64decode(get_settings().vault_signing_key, validate=True))
    except ValueError as exc:  # empty, not base64, or not 32 bytes
        raise HTTPException(503, "connections are not configured") from exc


def vault_public_key() -> str:
    """base64 raw public key handed to dm runtimes as SQUIRE_VAULT_PUBKEY."""
    raw = _signing_key().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


class VaultClient:
    def __init__(self, tenant):
        # A dm runtime's id is its tenant id; the vault checks it against SQUIRE_RUNTIME_ID,
        # so a request signed for one tenant cannot be replayed against another.
        self.runtime_id = tenant.id
        self.base = f"http://{urlsplit(tenant.internal_url).hostname}:{VAULT_PORT}"

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        key = _signing_key()
        # Sign the exact bytes sent, so serialization differences cannot break verification.
        body = b"" if payload is None else json.dumps(payload).encode()
        timestamp, nonce = str(int(time.time())), secrets.token_hex(16)
        signed = f"squire-vault-v1\n{self.runtime_id}\n{timestamp}\n{nonce}\n{method}\n{path}\n{hashlib.sha256(body).hexdigest()}"
        headers = {"X-Squire-Timestamp": timestamp, "X-Squire-Nonce": nonce,
                   "X-Squire-Signature": base64.b64encode(key.sign(signed.encode())).decode(),
                   "Content-Type": "application/json"}
        try:
            # 30 s: an approval executes at the provider inside this call, and a sleeping tenant has to wake.
            with httpx.Client(timeout=30) as client:
                response = client.request(method, self.base + path, content=body, headers=headers)
        except httpx.HTTPError as exc:
            raise HTTPException(503, "connections are temporarily unavailable") from exc
        if response.status_code >= 400:
            status = response.status_code if response.status_code in {404, 409, 422} else 503
            raise HTTPException(status, "your Squire could not complete this request")
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except ValueError as exc:
            raise HTTPException(503, "invalid response from your Squire") from exc
