"""Console sessions: a signed cookie, ``<admin key id>.<expiry epoch>.<HMAC-SHA256>``.

The cookie names the admin key, never carries it. Every request re-checks the key (a revoked key
ends its sessions at once) and the expiry. HttpOnly, SameSite=Strict, Path=/console; Secure when
DOORWAY_CONSOLE_SECURE_COOKIE is set (behind HTTPS).
"""

import hashlib
import hmac
import uuid

COOKIE = "doorway_console"
LIFETIME_SECONDS = 8 * 3600


def _mac(payload: str, secret: bytes) -> str:
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def sign_session(admin_id: uuid.UUID, expires: int, secret: bytes) -> str:
    payload = f"{admin_id}.{expires}"
    return f"{payload}.{_mac(payload, secret)}"


def read_session(value: str, secret: bytes, now: int) -> uuid.UUID | None:
    """The admin key id, or None for a cookie that is malformed, forged or expired."""
    try:
        admin_id, expires, mac = value.split(".")
        if not hmac.compare_digest(mac, _mac(f"{admin_id}.{expires}", secret)):
            return None
        if now >= int(expires):
            return None
        return uuid.UUID(admin_id)
    except ValueError:
        return None
