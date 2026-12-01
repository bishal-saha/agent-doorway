"""Policy decisions as pure functions: data in, decision out, no I/O.

Being pure makes every rule easy to unit-test and easy to explain: a refusal always names the
policy rule that caused it ("blocked by rule X"), which phase 6 writes into the audit log.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Literal

from agent_doorway.policy.model import GuardrailLevel, Policy


@dataclass(frozen=True)
class Decision:
    allowed: bool
    rule: str | None = None  # the policy key that refused, e.g. "teams.support.models"
    message: str = ""


@dataclass(frozen=True)
class GuardrailOutcome:
    action: Literal["allow", "flag", "block"]
    rules: tuple[str, ...] = ()


ALLOW = Decision(allowed=True)


def _matches(name: str, patterns: Iterable[str]) -> bool:
    # fnmatchcase, not fnmatch: fnmatch ignores case on some platforms; policy must not.
    return any(fnmatchcase(name, pattern) for pattern in patterns)


def model_allowed(policy: Policy, tenant_slug: str, team_slug: str, model: str) -> Decision:
    """The model name as the client sent it (alias or model) must match the tenant's list and,
    if the team has its own list, the team's too. A team can narrow the tenant, never widen it."""
    message = f"Model {model!r} is not allowed for team {tenant_slug}/{team_slug}."
    if not _matches(model, policy.models):
        return Decision(False, "models", message)
    team = policy.teams.get(team_slug)
    if team is not None and team.models is not None and not _matches(model, team.models):
        return Decision(False, f"teams.{team_slug}.models", message)
    return ALLOW


def tool_allowed(
    policy: Policy, tenant_slug: str, team_slug: str, server: str, tool: str
) -> Decision:
    """Tools are deny-by-default: only ``<server>.<tool>`` names matching the team's list pass."""
    name = f"{server}.{tool}"
    team = policy.teams.get(team_slug)
    patterns = team.tools if team is not None and team.tools is not None else ()
    if _matches(name, patterns):
        return ALLOW
    message = f"Tool {name!r} is not allowed for team {tenant_slug}/{team_slug}."
    return Decision(False, f"teams.{team_slug}.tools", message)


def guardrail_outcome(
    level: GuardrailLevel, hits: Iterable[str], disabled: Iterable[str]
) -> GuardrailOutcome:
    """What to do with the injection rules a request hit, at the tenant's guardrail level."""
    skipped = set(disabled)
    rules = tuple(rule for rule in hits if rule not in skipped)
    if level == "off" or not rules:
        return GuardrailOutcome("allow")
    return GuardrailOutcome("block" if level == "strict" else "flag", rules)
