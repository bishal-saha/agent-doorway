"""The policy schema: one YAML file per tenant, validated before it is ever used.

Every model forbids unknown keys, so a typo (``guardrail:`` for ``guardrails:``) is an error at load
time instead of a rule that silently does nothing. Budgets and body capture join the schema in
phase 6.
"""

from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

PiiKind = Literal["card", "iban", "email", "phone"]
GuardrailLevel = Literal["off", "standard", "strict"]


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


class TeamPolicy(_Strict):
    # None: the team inherits the tenant's models. Tools are deny-by-default (enforced in phase 5).
    models: tuple[str, ...] | None = None
    tools: tuple[str, ...] | None = None


class Policy(_Strict):
    version: Literal[1] = 1
    models: tuple[str, ...] = ("*",)
    guardrails: Guardrails = Guardrails()
    pii: PiiSettings = PiiSettings()
    rate_limits: RateLimits = RateLimits()
    teams: dict[str, TeamPolicy] = Field(default_factory=dict)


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
