"""Request and response bodies of the admin API (they are its OpenAPI contract)."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TenantIn(_In):
    slug: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=200)


class TeamIn(_In):
    slug: str = Field(min_length=1, max_length=40)


class KeyIn(_In):
    team: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=200)


class TenantOut(BaseModel):
    slug: str
    name: str


class TeamOut(BaseModel):
    tenant: str
    slug: str


class KeyOut(BaseModel):
    prefix: str
    name: str
    team: str
    created_at: datetime
    revoked_at: datetime | None


class CreatedKeyOut(BaseModel):
    """The only response that ever carries a raw key: store it now."""

    prefix: str
    key: str
    tenant: str
    team: str
