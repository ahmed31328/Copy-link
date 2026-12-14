"""
Security utilities: password hashing, HMAC session tokens, secure file tokens,
secret order codes, and rate limiting.
"""
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import defaultdict, deque
from typing import Optional

SECRET_KEY = os.environ.get("COPYLINK_SECRET_KEY", "copylink_prod_secret_2026_basrah_9f8e7d6c5b4a")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hex_dk = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), hex_dk)
    except Exception:
        return False


def create_session_token(user_id: int, role: str, shop_id: Optional[int] = None, ttl_seconds: int = 86400 * 7) -> str:
    payload = {
        "uid": user_id,
        "role": role,
        "sid": shop_id,
        "exp": int(time.time()) + ttl_seconds,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = raw.hex()
    sig = hmac.new(SECRET_KEY.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: str) -> Optional[dict]:
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected = hmac.new(SECRET_KEY.encode("utf-8"), b64.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(bytes.fromhex(b64).decode("utf-8"))
        if payload.get("exp", 0) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def generate_order_number() -> str:
    digits = "".join(secrets.choice("0123456789") for _ in range(5))
    return f"CL-2026-{digits}"


def generate_secret_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def generate_qr_token() -> str:
    return secrets.token_urlsafe(12)


def create_file_token(file_id: int, shop_id: int, order_id: int) -> str:
    msg = f"{file_id}:{shop_id}:{order_id}".encode("utf-8")
    return hmac.new(SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def verify_file_token(file_id: int, shop_id: int, order_id: int, token: str) -> bool:
    if not token:
        return False
    expected = create_file_token(file_id, shop_id, order_id)
    return hmac.compare_digest(expected, token)


class RateLimiter:
    """In-memory sliding-window rate limiter per key (IP/action)."""

    def __init__(self):
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, max_requests: int = 15, window_seconds: int = 60) -> bool:
        now = time.time()
        q = self._hits[key]
        while q and q[0] <= now - window_seconds:
            q.popleft()
        if len(q) >= max_requests:
            return False
        q.append(now)
        return True


rate_limiter = RateLimiter()
