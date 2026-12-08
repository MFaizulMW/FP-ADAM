"""Hash password & token sederhana (HMAC-SHA256), cukup untuk simulasi."""
import base64
import hashlib
import hmac
import json
import time

from .config import settings


def hash_password(username: str, password: str) -> str:
    # sama dengan seed: encode(sha256(nim || ':' || password), 'hex')
    return hashlib.sha256(f"{username}:{password}".encode()).hexdigest()


def verify_password(username: str, password: str, hashed: str) -> bool:
    return hmac.compare_digest(hash_password(username, password), hashed)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _sign(payload: str) -> str:
    return _b64(hmac.new(settings.secret_key.encode(), payload.encode(), hashlib.sha256).digest())


def create_token(uid: int, role: str, username: str) -> str:
    body = {"uid": uid, "role": role, "sub": username, "exp": int(time.time()) + settings.token_ttl_s}
    payload = _b64(json.dumps(body, separators=(",", ":")).encode())
    return f"{payload}.{_sign(payload)}"


def decode_token(token: str) -> dict | None:
    try:
        payload, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        body = json.loads(_unb64(payload))
        if body.get("exp", 0) < time.time():
            return None
        return body
    except (ValueError, json.JSONDecodeError):
        return None
