"""Request and response bodies of the admin API (they are its OpenAPI contract)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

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


class PolicyOut(BaseModel):
    tenant: str
    yaml: str | None  # None: the tenant has no file of its own (the default policy applies)


class ValidateIn(_In):
    tenant: str = Field(min_length=1, max_length=40)
    yaml: str = Field(max_length=200_000)


class ValidateOut(BaseModel):
    valid: bool
    errors: list[str]


class ApplyIn(_In):
    yaml: str = Field(max_length=200_000)


class ApplyOut(BaseModel):
    sha256: str


class UsageOut(BaseModel):
    key: str
    calls: int
    incomplete: int
    input_tokens: int
    output_tokens: int
    unpriced_calls: int
    cost_usd: str  # 6 decimals, as the CLI and the X-Doorway-Cost header show it
    models: list[str]


class BudgetOut(BaseModel):
    team: str
    monthly_usd: Decimal
    warn_at: Decimal
    spent_usd: Decimal
    used_pct: int


class AuditRowOut(BaseModel):
    """Metadata and short hashes only: the audit log never holds text."""

    seq: int
    created_at: datetime
    event: str
    team_id: uuid.UUID | None
    key_prefix: str | None
    task_id: str | None
    model: str | None
    tool: str | None
    action: str | None
    status_code: int | None
    input_tokens: int | None
    output_tokens: int | None
    cost_micros: int | None
    rules: list[str]
    prompt_sha256: str | None
    response_sha256: str | None
    detail: str | None


class ProblemOut(BaseModel):
    seq: int
    kind: str
    detail: str


class VerifyOut(BaseModel):
    ok: bool
    rows: int
    head_seq: int
    problems: list[ProblemOut]
    unfinished_calls: int
    checkpoints: int
    latest_checkpoint: int | None
    checkpoints_checked: bool


class PurgeIn(_In):
    task_id: str | None = Field(default=None, max_length=128)
    before: date | None = None


class PurgeOut(BaseModel):
    purged: int
