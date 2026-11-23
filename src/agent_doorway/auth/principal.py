"""Who is calling: the identity a valid API key resolves to."""

import uuid
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Principal:
    tenant_id: uuid.UUID
    tenant_slug: str
    team_id: uuid.UUID
    team_slug: str
    key_id: uuid.UUID
    key_prefix: str


class Authenticator(Protocol):
    async def authenticate(self, raw_key: str) -> Principal | None:
        """Return the principal for a valid, unrevoked key, or None. Never raises for bad keys."""
        ...
