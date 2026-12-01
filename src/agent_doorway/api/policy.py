"""Apply the caller's tenant policy to a request, before any provider sees it.

Order: model allowed? → tools allowed? → injection checks (flag or block) → PII redaction.
Refusals raise a GatewayError in the client's API shape; everything else comes back as response
headers. One log line records the decision with rule ids and counts only, never the prompt, a tool
argument or a tool result (phase 6 audits it).

Tool results are untrusted text (a ticket, a web page, an email) that the caller did not write, so
an injection found there only ever flags, even at the strict level: refusing the request would
break the agent loop on any poisoned ticket, which is the attacker's goal.
"""

import logging
from dataclasses import replace
from typing import Any

from fastapi import Request

from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Principal
from agent_doorway.guardrails.injection import scan
from agent_doorway.guardrails.pii import redact
from agent_doorway.policy.decide import guardrail_outcome, model_allowed
from agent_doorway.policy.model import PiiKind, Policy
from agent_doorway.policy.store import PolicyStore
from agent_doorway.policy.tools import declared_tools_allowed
from agent_doorway.providers.base import ChatRequest, ToolCall

log = logging.getLogger(__name__)


def apply_policy(
    request: Request, principal: Principal, canonical: ChatRequest
) -> tuple[ChatRequest, dict[str, str]]:
    """Return the request to send (redacted if the policy says so) and the headers to add."""
    store: PolicyStore = request.app.state.policies
    policy = store.get(principal.tenant_slug)
    tenant, team = principal.tenant_slug, principal.team_slug

    decision = model_allowed(policy, tenant, team, canonical.model)
    if not decision.allowed:
        rule = decision.rule or "models"
        _log(principal, "block", (rule,), "")
        raise GatewayError(403, "permission", decision.message, headers={"X-Doorway-Rules": rule})

    decision = declared_tools_allowed(policy, tenant, team, canonical.tools)
    if not decision.allowed:
        rule = decision.rule or "tools"
        _log(principal, "block", (rule,), "")
        raise GatewayError(403, "permission", decision.message, headers={"X-Doorway-Rules": rule})

    # Only user messages are the caller's input; the system prompt and earlier assistant turns
    # come from the application and the model, so scanning them would flag the app itself.
    hits = scan(m.content for m in canonical.messages if m.role == "user")
    outcome = guardrail_outcome(policy.guardrails.level, hits, policy.guardrails.disabled_rules)
    if outcome.action == "block":
        _log(principal, "block", outcome.rules, "")
        rule = outcome.rules[0]
        message = f"Blocked by policy: rule {rule} (guardrail level strict)."
        raise GatewayError(400, "invalid_request", message, headers={"X-Doorway-Rules": rule})

    headers: dict[str, str] = {}
    if outcome.action == "flag":
        headers["X-Doorway-Guardrail"] = "flagged"
        headers["X-Doorway-Rules"] = ",".join(outcome.rules)

    results = (r.content for m in canonical.messages for r in m.tool_results)
    result_outcome = guardrail_outcome(
        policy.guardrails.level, scan(results), policy.guardrails.disabled_rules
    )
    if result_outcome.action != "allow":  # flag or block: either way, only flag
        headers["X-Doorway-Guardrail"] = "flagged"
        headers["X-Doorway-Tool-Result-Rules"] = ",".join(result_outcome.rules)

    canonical, redactions = _redact(canonical, policy)
    if redactions:
        headers["X-Doorway-Redactions"] = redactions
    _log(principal, outcome.action, outcome.rules, redactions, result_outcome.rules)
    return canonical, headers


def _redact(canonical: ChatRequest, policy: Policy) -> tuple[ChatRequest, str]:
    """Redact the system prompt, every message, tool result and string inside tool-call
    arguments; return the new request and "kind=n,..." counts."""
    if not policy.pii.redact:
        return canonical, ""
    kinds: tuple[PiiKind, ...] = policy.pii.kinds
    total: dict[str, int] = {}

    def clean(text: str) -> str:
        cleaned, counts = redact(text, kinds)
        for kind, count in counts.items():
            total[kind] = total.get(kind, 0) + count
        return cleaned

    def clean_value(value: Any) -> Any:
        if isinstance(value, str):
            return clean(value)
        if isinstance(value, dict):
            return {key: clean_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean_value(item) for item in value]
        return value

    # replace(), not Message(...): a new field on Message must never be dropped by redaction.
    messages = tuple(
        replace(
            m,
            content=clean(m.content),
            tool_calls=tuple(
                ToolCall(c.id, c.name, clean_value(c.arguments)) for c in m.tool_calls
            ),
            tool_results=tuple(replace(r, content=clean(r.content)) for r in m.tool_results),
        )
        for m in canonical.messages
    )
    system = clean(canonical.system) if canonical.system is not None else None
    summary = ",".join(f"{kind}={total[kind]}" for kind in sorted(total))
    return replace(canonical, messages=messages, system=system), summary


def _log(
    principal: Principal,
    action: str,
    rules: tuple[str, ...],
    redactions: str,
    tool_result_rules: tuple[str, ...] = (),
) -> None:
    log.info(
        "policy tenant=%s team=%s action=%s rules=%s redactions=%s tool_result_rules=%s",
        principal.tenant_slug,
        principal.team_slug,
        action,
        ",".join(rules) or "-",
        redactions or "-",
        ",".join(tool_result_rules) or "-",
    )
