"""Per-run broker tokens: ``<payload>.<signature>``, where the payload names
the run, its agent and when the token expires, and the signature is an HMAC
with ``BROKER_SECRET``, which only the dispatcher and the brokers hold.

The brokers also check the run table, so a token stops working as soon as its
run finishes, not just when it expires.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Claims:
    run_id: str
    agent: str
    expires: int  # unix seconds


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: str, payload: str) -> str:
    return _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())


def mint(secret: str, run_id: str, agent: str, lifetime_s: int, now: float | None = None) -> str:
    if not secret:
        raise ValueError("BROKER_SECRET isn't set")
    expires = int((now if now is not None else time.time()) + lifetime_s)
    payload = _b64(json.dumps({"r": run_id, "a": agent, "e": expires}, separators=(",", ":")).encode())
    return f"{payload}.{_sign(secret, payload)}"


def verify(secret: str, token: str, now: float | None = None) -> Claims | None:
    """The token's claims, or None if it's forged, malformed or expired."""
    if not secret or not token or token.count(".") != 1:
        return None
    payload, signature = token.split(".")
    if not hmac.compare_digest(_sign(secret, payload), signature):
        return None
    try:
        data = json.loads(_unb64(payload))
        claims = Claims(run_id=str(data["r"]), agent=str(data["a"]), expires=int(data["e"]))
    except (ValueError, KeyError, TypeError):
        return None
    if claims.expires < (now if now is not None else time.time()):
        return None
    return claims
