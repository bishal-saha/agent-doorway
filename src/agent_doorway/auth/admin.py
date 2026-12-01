"""Admin keys: a separate scope from tenant keys (ADR 0011).

An admin key looks like ``dwa_1a2b3c4d_<43 random url-safe characters>``; only its sha256 hash
is stored, like a tenant key. The shapes differ on purpose, so neither can be mistaken for the
other, and a tenant key on the admin API is refused exactly like no key.
"""

import re
import secrets

from agent_doorway.auth.keys import NewKey, hash_key

ADMIN_KEY_PATTERN = re.compile(r"dwa_[0-9a-f]{8}_[A-Za-z0-9_-]{43}")


def generate_admin_key() -> NewKey:
    prefix = f"dwa_{secrets.token_hex(4)}"
    raw = f"{prefix}_{secrets.token_urlsafe(32)}"
    return NewKey(raw=raw, prefix=prefix, key_hash=hash_key(raw))


def looks_like_admin_key(raw: str) -> bool:
    return ADMIN_KEY_PATTERN.fullmatch(raw) is not None
