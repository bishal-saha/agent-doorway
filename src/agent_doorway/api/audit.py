"""The audit log in the request path.

A model call leaves two rows sharing a ``call_id``:

- ``call.start``, written **before** the model is called. If it can't be written within 2 s the
  request gets a 503 and the model is never called (fail closed, owner decision 2026-12-01): no
  call the gateway could have stopped goes unrecorded.
- ``call.end``, written after the answer (JSON) or when the stream ends, however it ends. If this
  one fails the answer still goes out (the provider has already answered and charged for it); the
  start row with no end is what ``doorway audit verify`` reports as an unfinished call.

A request refused before a call (policy, budget, guardrail) leaves one ``request.refused`` row,
written by the error handler; if that write fails the refusal is still returned.

Rows hold sha256 hashes of the bytes exchanged, never the text: the raw request body as received,
and the response bytes exactly as sent (the JSON body, or every byte of a stream). A client that
kept a disputed exchange can prove it by hashing it. 401s and 429s are not audited (ADR 0009).
"""

import hashlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime

import anyio
from fastapi import Request
from opentelemetry import trace

from agent_doorway.api.errors import GatewayError
from agent_doorway.audit.bodies import Part, captured, save_quietly
from agent_doorway.audit.log import (
    AUDIT_DOWN,
    AuditEntry,
    AuditUnavailable,
    append_bounded,
)
from agent_doorway.auth.principal import Principal
from agent_doorway.metering.usage import UsageEvent
from agent_doorway.policy.model import BodyCapture
from agent_doorway.policy.store import PolicyStore
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.dispatch import Served
from agent_doorway.telemetry.metrics import Metrics

log = logging.getLogger(__name__)

CLOSE_SECONDS = 2.0


@dataclass
class CallAudit:
    """What the request path learns about one call, written as its ``call.end`` row."""

    call_id: uuid.UUID
    prompt_sha256: str
    requested_model: str
    task: str | None
    started: float = field(default_factory=time.monotonic)
    rules: list[str] = field(default_factory=list)
    action: str = "allow"  # allow | flag | block
    usage: UsageEvent | None = None
    served: Served | None = None
    ended: bool = False
    # Only when the tenant captures bodies (ADR 0009): otherwise nothing beyond the hash is held.
    capture: BodyCapture | None = None
    request_body: bytes | None = None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def rules_in(headers: dict[str, str] | None) -> list[str]:
    raw = (headers or {}).get("X-Doorway-Rules", "")
    return [rule.strip() for rule in raw.split(",") if rule.strip()]


def remember_principal(request: Request, principal: Principal) -> None:
    """Called once auth and rate limiting have passed: from here on, refusals are audited."""
    request.state.principal = principal
    span = trace.get_current_span()  # the server span (TelemetryMiddleware)
    span.set_attribute("doorway.tenant", principal.tenant_slug)
    span.set_attribute("doorway.team", principal.team_slug)


def current_call(request: Request) -> CallAudit | None:
    call: CallAudit | None = getattr(request.state, "audit_call", None)
    return call


def _count(request: Request, action: str, rules: list[str]) -> None:
    principal: Principal | None = getattr(request.state, "principal", None)
    metrics: Metrics = request.app.state.metrics
    tenant = principal.tenant_slug if principal is not None else "none"
    for rule in rules:
        metrics.policy_decisions.labels(tenant=tenant, action=action, rule=rule).inc()


def _failed(request: Request, kind: str) -> None:
    metrics: Metrics = request.app.state.metrics
    metrics.audit_write_failures.labels(kind=kind).inc()


def note_block(request: Request, rule: str) -> None:
    """An output check blocked the answer: the call's end row says so."""
    call = current_call(request)
    if call is not None:
        call.action = "block"
        if rule not in call.rules:
            call.rules.append(rule)
            _count(request, "block", [rule])  # once: the error handler skips known rules


def note_usage(request: Request, event: UsageEvent) -> None:
    call = current_call(request)
    if call is not None:
        call.usage = event


async def _write(request: Request, entry: AuditEntry, kind: str) -> None:
    """Append, shielded from cancellation and bounded; a failure is logged, never raised."""
    with anyio.CancelScope(shield=True):
        try:
            await append_bounded(request.app.state.audit, entry)
        except AuditUnavailable as error:
            _failed(request, kind)
            log.error(
                "audit row not saved: event=%s tenant=%s (%s)", entry.event, entry.tenant_id, error
            )


async def audit_start(
    request: Request,
    principal: Principal,
    requested_model: str,
    task: str | None,
    policy_headers: dict[str, str],
) -> CallAudit:
    rules = rules_in(policy_headers)
    raw = await request.body()
    policies: PolicyStore = request.app.state.policies
    capture = policies.get(principal.tenant_slug).bodies
    keep = capture.capture != "off"
    call = CallAudit(
        call_id=uuid.uuid4(),
        prompt_sha256=sha256_hex(raw),
        requested_model=requested_model,
        task=task,
        rules=rules,
        action="flag" if rules else "allow",
        capture=capture if keep else None,
        request_body=raw if keep else None,
    )
    entry = AuditEntry(
        tenant_id=principal.tenant_id,
        event="call.start",
        call_id=call.call_id,
        team_id=principal.team_id,
        key_prefix=principal.key_prefix,
        task_id=task,
        requested_model=requested_model,
        action=call.action,
        rules=tuple(sorted(rules)),
        prompt_sha256=call.prompt_sha256,
    )
    try:
        await append_bounded(request.app.state.audit, entry)
    except AuditUnavailable as error:
        _failed(request, "start")
        request.state.audit_skip = True  # the error handler must not try (and wait) again
        log.error(
            "audit start not saved, call refused: tenant=%s (%s)", principal.tenant_slug, error
        )
        raise GatewayError(503, "audit_unavailable", AUDIT_DOWN) from None
    request.state.audit_call = call
    _count(request, "flag", rules)
    return call


def _fallback(request: Request, call: CallAudit, served: Served) -> bool:
    router: ProviderRouter = request.app.state.providers
    try:
        first = router.resolve(call.requested_model)[0]
    except Exception:  # an alias removed since: no first target to compare with
        return False
    return first.model != served.model


async def audit_end(
    request: Request,
    principal: Principal,
    call: CallAudit,
    status_code: int,
    response_sha256: str | None,
    response_body: bytes | None = None,
    sse: bool = False,
) -> None:
    if call.ended:
        return
    call.ended = True
    usage, served = call.usage, call.served
    entry = AuditEntry(
        tenant_id=principal.tenant_id,
        event="call.end",
        call_id=call.call_id,
        team_id=principal.team_id,
        key_prefix=principal.key_prefix,
        task_id=call.task,
        requested_model=call.requested_model,
        provider=served.provider if served else None,
        model=served.model if served else None,
        attempts=served.attempts if served else None,
        fallback=_fallback(request, call, served) if served else None,
        input_tokens=usage.input_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        cost_micros=usage.cost_micros if usage else None,
        latency_ms=int((time.monotonic() - call.started) * 1000),
        status_code=status_code,
        action=call.action,
        rules=tuple(sorted(set(call.rules))),
        prompt_sha256=call.prompt_sha256,
        response_sha256=response_sha256,
    )
    await _write(request, entry, "end")
    if call.capture is not None and call.request_body is not None:
        parts: list[tuple[Part, bytes, str]] = [("request", call.request_body, call.prompt_sha256)]
        if response_body is not None and response_sha256 is not None:
            parts.append(("response", response_body, response_sha256))
        bodies = captured(
            call.capture,
            principal.tenant_id,
            call.call_id,
            call.task,
            parts,
            sse,
            datetime.now(UTC),
        )
        on_failure = request.app.state.metrics.audit_write_failures.labels(kind="body").inc
        await save_quietly(request.app.state.bodies, bodies, on_failure)


async def audit_error(request: Request, error: GatewayError, body: bytes) -> None:
    """From the error handler: end the open call with the error, or record a refusal."""
    principal: Principal | None = getattr(request.state, "principal", None)
    if principal is None or getattr(request.state, "audit_skip", False):
        return  # 401 and 429 (no principal yet), or the audit log is the problem itself
    call = current_call(request)
    rules = rules_in(error.headers)
    if call is not None and not call.ended:
        if rules:
            new = [rule for rule in rules if rule not in call.rules]
            _count(request, "block", new)
            call.action = "block"
            call.rules.extend(new)
        await audit_end(request, principal, call, error.status, sha256_hex(body), body)
        return
    entry = AuditEntry(
        tenant_id=principal.tenant_id,
        event="request.refused",
        team_id=principal.team_id,
        key_prefix=principal.key_prefix,
        task_id=_task_header(request),
        status_code=error.status,
        action="block",
        rules=tuple(sorted(set(rules))),
        prompt_sha256=sha256_hex(await request.body()),
        response_sha256=sha256_hex(body),
    )
    _count(request, "block", sorted(set(rules)))
    await _write(request, entry, "refusal")


def _task_header(request: Request) -> str | None:
    from agent_doorway.api.metering import TASK_ID

    raw = request.headers.get("x-task-id")
    return raw if raw is not None and TASK_ID.fullmatch(raw) else None


async def hashed_body(
    chunks: AsyncIterator[str | bytes],
    request: Request,
    principal: Principal,
    call: CallAudit,
) -> AsyncIterator[str | bytes]:
    """A streaming response body, hashed as it is sent; the call's end row is written when it
    ends, however it ends (finished, failed, or closed because the client went away)."""
    digest = hashlib.sha256()
    kept: list[bytes] | None = [] if call.capture is not None else None
    try:
        async for chunk in chunks:
            data = chunk.encode() if isinstance(chunk, str) else chunk
            digest.update(data)
            if kept is not None:
                kept.append(data)
            yield chunk
    finally:
        try:
            closer = getattr(chunks, "aclose", None)
            if closer is not None:
                # Close the inner streams first: they write the usage record the end row reads.
                with anyio.CancelScope(shield=True), anyio.move_on_after(CLOSE_SECONDS):
                    await closer()
        finally:
            sent = b"".join(kept) if kept is not None else None
            await audit_end(request, principal, call, 200, digest.hexdigest(), sent, sse=True)
