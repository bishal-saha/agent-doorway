"""Tenant API keys: generate them, hash them, recognise their shape.

A key looks like ``dw_1a2b3c4d_<43 random url-safe characters>``. Only its sha256 hash is stored.
The short prefix (``dw_1a2b3c4d``) is stored too, so people can tell keys apart in lists and logs
without the secret ever being shown again.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass

KEY_PATTERN = re.compile(r"dw_[0-9a-f]{8}_[A-Za-z0-9_-]{43}")


@dataclass(frozen=True)
class NewKey:
    raw: str  # shown to the user once, never stored
    prefix: str  # "dw_" + 8 hex characters, safe to display
    key_hash: str  # sha256 hex of raw, what the database keeps


def hash_key(raw: str) -> str:
    # A plain sha256 is enough here (no bcrypt/argon2): the key carries 256 bits of randomness,
    # so there is nothing to brute-force. Slow hashes protect low-entropy passwords.
    return hashlib.sha256(raw.encode()).hexdigest()


def generate_key() -> NewKey:
    prefix = f"dw_{secrets.token_hex(4)}"
    raw = f"{prefix}_{secrets.token_urlsafe(32)}"
    return NewKey(raw=raw, prefix=prefix, key_hash=hash_key(raw))


def looks_like_key(raw: str) -> bool:
    return KEY_PATTERN.fullmatch(raw) is not None
