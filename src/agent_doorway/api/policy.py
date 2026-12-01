"""Apply the caller's tenant policy to a request, before any provider sees it.

Order: model allowed? → injection checks (flag or block) → PII redaction. Refusals raise a
GatewayError in the client's API shape; everything else comes back as response headers. One log
line records the decision with rule ids and counts only, never the prompt (phase 6 audits it).
"""

import logging
from dataclasses import replace

from fastapi import Request

from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Principal
from agent_doorway.guardrails.injection import scan
from agent_doorway.guardrails.pii import redact
from agent_doorway.policy.decide import guardrail_outcome, model_allowed
from agent_doorway.policy.model import PiiKind, Policy
from agent_doorway.policy.store import PolicyStore
from agent_doorway.providers.base import ChatRequest, Message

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
        _log(principal, "block", (decision.rule or "models",), "")
        raise GatewayError(403, "permission", decision.message)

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

    canonical, redactions = _redact(canonical, policy)
    if redactions:
        headers["X-Doorway-Redactions"] = redactions
    _log(principal, outcome.action, outcome.rules, redactions)
    return canonical, headers


def _redact(canonical: ChatRequest, policy: Policy) -> tuple[ChatRequest, str]:
    """Redact the system prompt and every message; return the new request and "kind=n,..."."""
    if not policy.pii.redact:
        return canonical, ""
    kinds: tuple[PiiKind, ...] = policy.pii.kinds
    total: dict[str, int] = {}

    def clean(text: str) -> str:
        cleaned, counts = redact(text, kinds)
        for kind, count in counts.items():
            total[kind] = total.get(kind, 0) + count
        return cleaned

    messages = tuple(Message(m.role, clean(m.content)) for m in canonical.messages)
    system = clean(canonical.system) if canonical.system is not None else None
    summary = ",".join(f"{kind}={total[kind]}" for kind in sorted(total))
    return replace(canonical, messages=messages, system=system), summary


def _log(principal: Principal, action: str, rules: tuple[str, ...], redactions: str) -> None:
    log.info(
        "policy tenant=%s team=%s action=%s rules=%s redactions=%s",
        principal.tenant_slug,
        principal.team_slug,
        action,
        ",".join(rules) or "-",
        redactions or "-",
    )
