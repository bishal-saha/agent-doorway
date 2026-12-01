"""Captured bodies: the prompt and response text a tenant chose to keep (ADR 0009).

The audit chain never holds text, only sha256 hashes. A tenant whose policy says
``bodies.capture: redacted`` or ``full`` also gets the text, in a separate table:

- ``full``: the exact bytes that were hashed (so hashing the stored text gives the audit hash);
- ``redacted``: the same, with every JSON string run through the PII redactor (all four kinds);
  in a stream, the answer text of all events is joined and redacted as one (models split an
  email or card number across events), every other event on its own.

Each captured body expires after the tenant's ``retention_days`` and is deleted by a loop in the
gateway. ``doorway bodies purge`` deletes on request (erasure). Every purge appends a
``bodies.purged`` row to the tenant's chain with its filter and count. Deleting bodies never
breaks ``audit verify``: the chain holds only their hashes.

Capturing is fail open: a body that can't be saved is a warning, never a failed call.
"""

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from typing import Any, Literal, Protocol

import anyio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.audit.log import AuditEntry, AuditLog, AuditUnavailable, append_in_session
from agent_doorway.db.models import CapturedBodyRow
from agent_doorway.guardrails.pii import redact
from agent_doorway.policy.model import BodyCapture, CaptureLevel, PiiKind

log = logging.getLogger(__name__)

Part = Literal["request", "response"]
ALL_KINDS: tuple[PiiKind, ...] = ("card", "iban", "email", "phone")


@dataclass(frozen=True)
class CapturedBody:
    tenant_id: uuid.UUID
    call_id: uuid.UUID
    task_id: str | None
    part: str  # request | response
    level: str  # redacted | full
    sha256: str  # the audit hash of the original bytes
    content: str
    captured_at: datetime
    expires_at: datetime


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value, ALL_KINDS)[0]
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    return value


def _redact_json(text: str) -> str:
    try:
        parsed = json.loads(text)
    except ValueError:
        return redact(text, ALL_KINDS)[0]  # not JSON: redact it as plain text
    return json.dumps(_redact_value(parsed), ensure_ascii=False)


def _text_slot(event: Any) -> tuple[dict[str, Any], str] | None:
    """Where a streamed event carries answer text: the OpenAI shape's ``choices[0].delta.content``
    or the Anthropic shape's ``text_delta``. None for every other event."""
    if not isinstance(event, dict):
        return None
    choices = event.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        delta = choices[0].get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            return delta, "content"
    delta = event.get("delta")
    if isinstance(delta, dict) and delta.get("type") == "text_delta":
        if isinstance(delta.get("text"), str):
            return delta, "text"
    return None


def _redact_stream(text: str) -> str:
    """Models stream a few characters per event, so an email or card number is split across
    events and no single event matches. The answer text of all events is joined and redacted
    as one; the whole redacted text goes into the first text event and the others are emptied,
    so the stored stream keeps its shape. Every other event is redacted on its own."""
    lines = text.split("\n")
    slots: list[tuple[int, Any, dict[str, Any], str]] = []
    for number, line in enumerate(lines):
        payload = line[5:].strip() if line.startswith("data:") else None
        if payload is None or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            lines[number] = "data: " + redact(payload, ALL_KINDS)[0]
            continue
        slot = _text_slot(event)
        if slot is None:
            lines[number] = "data: " + json.dumps(_redact_value(event), ensure_ascii=False)
        else:
            slots.append((number, event, *slot))
    joined = "".join(holder[key] for _, _, holder, key in slots)
    redacted = redact(joined, ALL_KINDS)[0]
    for position, (number, event, holder, key) in enumerate(slots):
        holder[key] = redacted if position == 0 else ""
        lines[number] = "data: " + json.dumps(_redact_value(event), ensure_ascii=False)
    return "\n".join(lines)


def redact_body(text: str, sse: bool) -> str:
    return _redact_stream(text) if sse else _redact_json(text)


def captured(
    settings: BodyCapture,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    task_id: str | None,
    parts: list[tuple[Part, bytes, str]],
    sse: bool,
    now: datetime,
) -> list[CapturedBody]:
    """The rows to keep for one call; ``parts`` are (part, bytes, sha256 of those bytes)."""
    level: CaptureLevel = settings.capture
    if level == "off":
        return []
    rows = []
    for part, data, digest in parts:
        # JSON over HTTP is UTF-8; "replace" keeps a stray byte from losing the whole body.
        text = data.decode("utf-8", errors="replace")
        if level == "redacted":
            text = redact_body(text, sse=sse and part == "response")
        rows.append(
            CapturedBody(
                tenant_id=tenant_id,
                call_id=call_id,
                task_id=task_id,
                part=part,
                level=level,
                sha256=digest,
                content=text,
                captured_at=now,
                expires_at=now + timedelta(days=settings.retention_days),
            )
        )
    return rows


class BodyStore(Protocol):
    async def save(self, bodies: list[CapturedBody]) -> None: ...

    async def purge(self, tenant_id: uuid.UUID, task_id: str | None, before: date | None) -> int:
        """Delete the tenant's bodies (only this task's, only those captured before this UTC
        day, when given) and append a ``bodies.purged`` row. Returns how many were deleted."""
        ...

    async def purge_expired(self, now: datetime) -> int: ...


def _detail(task_id: str | None, before: date | None, count: int) -> str:
    return f"task_id={task_id or '*'} before={before.isoformat() if before else '*'} count={count}"


def _cutoff(before: date) -> datetime:
    return datetime.combine(before, day_time.min, tzinfo=UTC)


def _purged_entry(tenant_id: uuid.UUID, task_id: str | None, detail: str) -> AuditEntry:
    return AuditEntry(tenant_id=tenant_id, event="bodies.purged", task_id=task_id, detail=detail)


class MemoryBodyStore:
    """For tests and single-process demos; purges are recorded in ``audit``."""

    def __init__(self, audit: AuditLog) -> None:
        self.bodies: list[CapturedBody] = []
        self._audit = audit

    async def save(self, bodies: list[CapturedBody]) -> None:
        self.bodies.extend(bodies)

    def _matches(
        self, body: CapturedBody, tenant_id: uuid.UUID, task_id: str | None, before: date | None
    ) -> bool:
        return (
            body.tenant_id == tenant_id
            and (task_id is None or body.task_id == task_id)
            and (before is None or body.captured_at < _cutoff(before))
        )

    async def purge(self, tenant_id: uuid.UUID, task_id: str | None, before: date | None) -> int:
        kept = [b for b in self.bodies if not self._matches(b, tenant_id, task_id, before)]
        count = len(self.bodies) - len(kept)
        self.bodies = kept
        await self._audit.append(_purged_entry(tenant_id, task_id, _detail(task_id, before, count)))
        return count

    async def purge_expired(self, now: datetime) -> int:
        expired: dict[uuid.UUID, int] = {}
        for body in self.bodies:
            if body.expires_at <= now:
                expired[body.tenant_id] = expired.get(body.tenant_id, 0) + 1
        self.bodies = [b for b in self.bodies if b.expires_at > now]
        for tenant_id, count in expired.items():
            await self._audit.append(_purged_entry(tenant_id, None, f"expired count={count}"))
        return sum(expired.values())


def _to_body(row: CapturedBodyRow) -> CapturedBody:
    return CapturedBody(
        tenant_id=row.tenant_id,
        call_id=row.call_id,
        task_id=row.task_id,
        part=row.part,
        level=row.level,
        sha256=row.sha256,
        content=row.content,
        captured_at=row.captured_at,
        expires_at=row.expires_at,
    )


async def show_in_session(
    session: AsyncSession, tenant_id: uuid.UUID, task_id: str
) -> list[CapturedBody]:
    found = await session.scalars(
        select(CapturedBodyRow)
        .where(CapturedBodyRow.tenant_id == tenant_id, CapturedBodyRow.task_id == task_id)
        .order_by(CapturedBodyRow.captured_at, CapturedBodyRow.part)
    )
    return [_to_body(row) for row in found]


async def purge_in_session(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    task_id: str | None,
    before: date | None,
    now: datetime,
    actor: Any = None,
) -> int:
    """Delete and record the purge in one transaction: both happen, or neither."""
    query = delete(CapturedBodyRow).where(CapturedBodyRow.tenant_id == tenant_id)
    if task_id is not None:
        query = query.where(CapturedBodyRow.task_id == task_id)
    if before is not None:
        query = query.where(CapturedBodyRow.captured_at < _cutoff(before))
    count = (await session.execute(query)).rowcount  # type: ignore[attr-defined]
    entry = _purged_entry(tenant_id, task_id, _detail(task_id, before, count))
    if actor is not None:  # an admin key (API) or "cli": who erased it
        entry = replace(entry, key_prefix=actor.prefix)
    try:
        await append_in_session(session, entry, now)
    except Exception as error:  # fail closed: no audit row, no purge (the delete rolls back)
        raise AuditUnavailable(type(error).__name__) from error
    return int(count)


class SqlBodyStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    async def save(self, bodies: list[CapturedBody]) -> None:
        async with self._sessions.begin() as session:
            session.add_all(
                CapturedBodyRow(
                    id=uuid.uuid4(),
                    tenant_id=b.tenant_id,
                    call_id=b.call_id,
                    task_id=b.task_id,
                    part=b.part,
                    level=b.level,
                    sha256=b.sha256,
                    content=b.content,
                    captured_at=b.captured_at,
                    expires_at=b.expires_at,
                )
                for b in bodies
            )

    async def purge(self, tenant_id: uuid.UUID, task_id: str | None, before: date | None) -> int:
        async with self._sessions.begin() as session:
            return await purge_in_session(session, tenant_id, task_id, before, self._clock())

    async def purge_expired(self, now: datetime) -> int:
        total = 0
        async with self._sessions() as session:
            tenants = list(
                await session.scalars(
                    select(CapturedBodyRow.tenant_id)
                    .where(CapturedBodyRow.expires_at <= now)
                    .group_by(CapturedBodyRow.tenant_id)
                )
            )
        for tenant_id in tenants:  # one transaction per tenant: its delete and its audit row
            async with self._sessions.begin() as session:
                result = await session.execute(
                    delete(CapturedBodyRow).where(
                        CapturedBodyRow.tenant_id == tenant_id, CapturedBodyRow.expires_at <= now
                    )
                )
                count = int(result.rowcount)  # type: ignore[attr-defined]
                if count:
                    entry = _purged_entry(tenant_id, None, f"expired count={count}")
                    await append_in_session(session, entry, self._clock())
                total += count
        return total


_warned_at = float("-inf")


async def save_quietly(
    store: BodyStore,
    bodies: list[CapturedBody],
    on_failure: Callable[[], None] | None = None,
) -> None:
    """Fail open, bounded to 2 s: a lost body is a warning (at most once a minute)."""
    global _warned_at
    if not bodies:
        return
    with anyio.CancelScope(shield=True):
        try:
            with anyio.fail_after(2.0):
                await store.save(bodies)
        except Exception as error:  # bodies are optional; the chain is not
            if on_failure is not None:
                on_failure()
            now = time.monotonic()
            if now - _warned_at >= 60:
                _warned_at = now
                log.warning(
                    "captured body not saved (%s); the call went ahead", type(error).__name__
                )


async def purge_loop(store: BodyStore, interval: float) -> None:
    """Delete expired bodies every ``interval`` seconds, until cancelled."""
    while True:
        try:
            await store.purge_expired(datetime.now(UTC))
        except Exception as error:  # the next round tries again
            log.warning("expired bodies not purged (%s)", type(error).__name__)
        await anyio.sleep(interval)
