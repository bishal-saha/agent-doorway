"""The policy schema: one YAML file per tenant, validated before it is ever used.

Every model forbids unknown keys, so a typo (``guardrail:`` for ``guardrails:``) is an error at load
time instead of a rule that silently does nothing.
"""

import re
from decimal import Decimal
from ipaddress import ip_address
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent_doorway.egress.policy import EgressPolicy, check_address

PiiKind = Literal["card", "iban", "email", "phone"]
GuardrailLevel = Literal["off", "standard", "strict"]
CaptureLevel = Literal["off", "redacted", "full"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RateLimits(_Strict):
    """Requests per minute; None keeps the gateway-wide setting, 0 turns the limit off."""

    key_per_minute: int | None = Field(default=None, ge=0)
    tenant_per_minute: int | None = Field(default=None, ge=0)


class Guardrails(_Strict):
    # off: no checks; standard: flag in headers and logs; strict: refuse the request.
    level: GuardrailLevel = "standard"
    disabled_rules: tuple[str, ...] = ()

    @field_validator("level", mode="before")
    @classmethod
    def _bare_off(cls, value: object) -> object:
        # YAML 1.1 (PyYAML) reads a bare `off` as False; the author meant the level "off".
        # Only False is mapped: `on`/True stays an error rather than guessing a level.
        return "off" if value is False else value


class PiiSettings(_Strict):
    redact: bool = False
    kinds: tuple[PiiKind, ...] = ("card", "iban", "email", "phone")


class Budget(_Strict):
    """A team's spend limit per calendar month (UTC), in USD. ``warn_at`` is the share of it at
    which responses start carrying a warning header."""

    monthly_usd: Decimal = Field(gt=0)
    warn_at: Decimal = Field(default=Decimal("0.8"), gt=0, le=1)

    @field_validator("monthly_usd", "warn_at", mode="before")
    @classmethod
    def _exact(cls, value: Any) -> Any:
        # YAML reads 25.50 as a float; going through str keeps what the author wrote.
        return str(value) if isinstance(value, float) else value

    @field_validator("monthly_usd")
    @classmethod
    def _at_least_a_micro_dollar(cls, value: Decimal) -> Decimal:
        # Spend is counted in whole micro-dollars; a smaller budget would be a limit of zero.
        if value < Decimal("0.000001"):
            raise ValueError("monthly_usd must be at least 0.000001 (one micro-dollar)")
        return value


class BodyCapture(_Strict):
    """Whether the gateway keeps prompt and response text (ADR 0009). ``off``: hashes only, in the
    audit log. ``redacted``: kept after PII redaction. ``full``: kept as sent, byte for byte (for
    dev/test tenants and short investigations). Kept ``retention_days``, then purged."""

    capture: CaptureLevel = "off"
    retention_days: int = Field(default=30, ge=1, le=3650)

    @field_validator("capture", mode="before")
    @classmethod
    def _bare_off(cls, value: object) -> object:
        # YAML 1.1 reads a bare `off` (or `Off`) as False; the author meant the level "off".
        return "off" if value is False else value


class TeamPolicy(_Strict):
    # None: the team inherits the tenant's models. Tools are deny-by-default (enforced in phase 5).
    models: tuple[str, ...] | None = None
    tools: tuple[str, ...] | None = None
    budget: Budget | None = None


SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,38}")


class McpServer(_Strict):
    """An upstream MCP server the tenant's agents reach through ``/v1/mcp/<name>``."""

    url: str
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)

    @field_validator("url")
    @classmethod
    def _plain_http_url(cls, value: str) -> str:
        # Messages never repeat the URL: it could carry credentials.
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("must be an http:// or https:// URL with a host")
        if parts.username is not None or parts.password is not None:
            raise ValueError("must not contain a user name or password")
        if parts.fragment:
            raise ValueError("must not contain a #fragment")
        try:
            literal = ip_address(parts.hostname)
        except ValueError:
            return value  # a name: checked when connecting, against every address it resolves to
        # A literal IP is checked now only for the addresses that are never allowed; whether an
        # internal address is allowed depends on the operator's egress settings, known at connect.
        if check_address(parts.hostname, literal, EgressPolicy()) == "egress.metadata":
            raise ValueError("points at a cloud metadata address, which is never allowed")
        return value


class Policy(_Strict):
    version: Literal[1] = 1
    models: tuple[str, ...] = ("*",)
    guardrails: Guardrails = Guardrails()
    pii: PiiSettings = PiiSettings()
    rate_limits: RateLimits = RateLimits()
    teams: dict[str, TeamPolicy] = Field(default_factory=dict)
    mcp_servers: dict[str, McpServer] = Field(default_factory=dict)
    bodies: BodyCapture = BodyCapture()

    @field_validator("mcp_servers")
    @classmethod
    def _server_names(cls, value: dict[str, McpServer]) -> dict[str, McpServer]:
        for name in value:
            if not SERVER_NAME.fullmatch(name):
                raise ValueError("server names use 1-39 lowercase letters, digits or hyphens")
        return value


class PolicyError(Exception):
    """A policy file that can't be used. The message names the place, never the bad value."""

    def __init__(self, source: str, message: str) -> None:
        super().__init__(f"{source}: {message}")
        self.source = source
        self.message = message


def parse_policy(text: str, source: str) -> Policy:
    """Parse and validate one policy file. ``source`` names the file in error messages."""
    try:
        # safe_load builds only plain data (dicts, lists, strings, numbers): a YAML tag such as
        # !!python/object can never create objects or run code.
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        raise PolicyError(source, f"not valid YAML{where}") from None
    if data is None:
        # An empty file is far more often a half-written save than an intent to allow everything.
        raise PolicyError(source, "the file is empty; write at least `version: 1`")
    if not isinstance(data, dict):
        raise PolicyError(source, "the top level must be a mapping of settings")
    try:
        return Policy.model_validate(data)
    except ValidationError as exc:
        first = exc.errors(include_input=False)[0]
        location = ".".join(str(part) for part in first["loc"]) or "policy"
        raise PolicyError(source, f"{location}: {first['msg']}") from None
