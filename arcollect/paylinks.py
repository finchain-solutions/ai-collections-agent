"""Signed pay links.

A link names the invoice, an optional amount cap (for "pay the undisputed part")
and an expiry, signed with HMAC-SHA256. It carries no price: the amount charged
is read from the ledger when the customer clicks, so a link from an old
reminder never charges more than is still open, and editing the link breaks
the signature.
"""
import base64
import hashlib
import hmac
import json


class LinkError(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _key(secret) -> bytes:
    key = secret.encode() if isinstance(secret, str) else bytes(secret)
    if len(key) < 32:
        raise ValueError("Pay link secret must be at least 32 bytes")
    return key


def make_token(secret, invoice_id: str, expires_at: float, max_amount: int | None = None) -> str:
    payload = {"v": 1, "inv": invoice_id, "exp": int(expires_at)}
    if max_amount is not None:
        payload["max"] = int(max_amount)
    body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    sig = _b64(hmac.new(_key(secret), body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_token(secret, token: str, now: float) -> dict:
    try:
        body, sig = token.split(".")
        expected = _b64(hmac.new(_key(secret), body.encode(), hashlib.sha256).digest())
    except ValueError:
        raise LinkError("Malformed pay link") from None
    if not hmac.compare_digest(sig.encode(), expected.encode()):
        raise LinkError("Invalid pay link signature")
    try:
        payload = json.loads(_unb64(body))
    except (ValueError, UnicodeDecodeError):
        raise LinkError("Malformed pay link") from None
    if payload.get("v") != 1 or not isinstance(payload.get("inv"), str):
        raise LinkError("Unsupported pay link")
    if now > payload["exp"]:
        raise LinkError("This pay link has expired")
    return payload
