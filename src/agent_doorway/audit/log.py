"""Where audit rows are kept, appended one at a time per tenant.

``SqlAuditLog.append`` runs in one transaction: it locks the tenant's head row (``audit_heads``,
``SELECT ... FOR UPDATE``), builds the next row from it, inserts the row and moves the head. So
concurrent requests, on any number of gateway processes, queue on that lock and the chain stays one
line with no duplicate ``seq``. ``created_at`` is stamped inside the lock, so times follow ``seq``.

``append_bounded`` is what the request path calls: any failure, or an append that takes more than
2 seconds, becomes ``AuditUnavailable``. Before a model or tool call that means "don't make the
call" (fail closed, owner decision 2026-12-01).
"""

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any, Protocol

import anyio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.audit.chain import GENESIS, AuditRow, row_hash
from agent_doorway.db.models import AuditEvent, AuditHead

APPEND_SECONDS = 2.0
AUDIT_DOWN = "The audit log can't be written right now, so the call was not made. Try again later."


@dataclass(frozen=True)
class AuditEntry:
    """What a caller hands to the log: a row without its place in the chain."""

    tenant_id: uuid.UUID
    event: str
    call_id: uuid.UUID | None = None
    team_id: uuid.UUID | None = None
    key_prefix: str | None = None
    task_id: str | None = None
    requested_model: str | None = None
    provider: str | None = None
    model: str | None = None
    attempts: int | None = None
    fallback: bool | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_micros: int | None = None
    latency_ms: int | None = None
    status_code: int | None = None
    action: str | None = None
    rules: tuple[str, ...] = ()
    tool: str | None = None
    server: str | None = None
    prompt_sha256: str | None = None
    response_sha256: str | None = None
    detail: str | None = None


class AuditUnavailable(Exception):
    """The audit log couldn't take a row in time."""


class AuditLog(Protocol):
    async def append(self, entry: AuditEntry) -> AuditRow: ...

    def rows(self, tenant_id: uuid.UUID) -> AsyncIterator[AuditRow]:
        """The tenant's rows in ``seq`` order."""
        ...

    async def head(self, tenant_id: uuid.UUID) -> tuple[int, str]:
        """``(seq, row_hash)`` of the last row; ``(0, GENESIS)`` when there is none."""
        ...

    async def tenants(self) -> list[uuid.UUID]:
        """Every tenant with at least one row (whose chain a checkpoint can cover)."""
        ...


# Column sizes (migration 0003). Some values come from clients (a model or tool name, a task id):
# a value the database would refuse must not turn into a false "audit down" 503, so it is cut to
# size, and NUL (which Postgres text can't hold) replaced, before the row is hashed and stored.
LIMITS = {
    "event": 32,
    "key_prefix": 12,  # tenant keys 11, admin keys 12
    "task_id": 128,
    "requested_model": 200,
    "provider": 40,
    "model": 200,
    "action": 8,
    "tool": 200,
    "server": 40,
    "detail": 500,
}
RULE_LIMIT = 100


def _fit(value: str, limit: int) -> str:
    return value.replace("\x00", "\ufffd")[:limit]


def next_row(entry: AuditEntry, seq: int, prev_hash: str, now: datetime) -> AuditRow:
    values: dict[str, Any] = {f.name: getattr(entry, f.name) for f in fields(entry)}
    for name, limit in LIMITS.items():
        if isinstance(values[name], str):
            values[name] = _fit(values[name], limit)
    values["rules"] = tuple(_fit(rule, RULE_LIMIT) for rule in values["rules"])
    row = AuditRow(id=uuid.uuid4(), seq=seq, created_at=now, prev_hash=prev_hash, **values)
    return AuditRow(**{**_values(row), "row_hash": row_hash(prev_hash, row)})


def _values(row: AuditRow) -> dict[str, Any]:
    return {f.name: getattr(row, f.name) for f in fields(row)}


def _now() -> datetime:
    return datetime.now(UTC)


async def append_bounded(log: AuditLog, entry: AuditEntry) -> AuditRow:
    try:
        with anyio.fail_after(APPEND_SECONDS):
            return await log.append(entry)
    except Exception as error:  # a slow or broken store: the caller decides what that means
        raise AuditUnavailable(type(error).__name__) from error


class MemoryAuditLog:
    """For tests and single-process demos."""

    def __init__(self, clock: Callable[[], datetime] = _now) -> None:
        self._clock = clock
        self._chains: dict[uuid.UUID, list[AuditRow]] = {}
        self._lock = anyio.Lock()

    async def append(self, entry: AuditEntry) -> AuditRow:
        async with self._lock:
            chain = self._chains.setdefault(entry.tenant_id, [])
            seq, prev = (chain[-1].seq, chain[-1].row_hash) if chain else (0, GENESIS)
            row = next_row(entry, seq + 1, prev, self._clock())
            chain.append(row)
            return row

    async def rows(self, tenant_id: uuid.UUID) -> AsyncIterator[AuditRow]:
        for row in list(self._chains.get(tenant_id, [])):
            yield row

    async def head(self, tenant_id: uuid.UUID) -> tuple[int, str]:
        chain = self._chains.get(tenant_id)
        return (chain[-1].seq, chain[-1].row_hash) if chain else (0, GENESIS)

    async def tenants(self) -> list[uuid.UUID]:
        return [tenant for tenant, chain in self._chains.items() if chain]

    def replace_rows(self, tenant_id: uuid.UUID, rows: list[AuditRow]) -> None:
        """Tests only: what an attacker with write access to the store could do."""
        self._chains[tenant_id] = rows


def from_db(event: AuditEvent) -> AuditRow:
    values = {f.name: getattr(event, f.name) for f in fields(AuditRow)}
    values["rules"] = tuple(event.rules or ())
    return AuditRow(**values)


async def append_in_session(session: AsyncSession, entry: AuditEntry, now: datetime) -> AuditRow:
    """Append inside the caller's transaction (so a purge and its audit row commit together)."""
    await session.execute(
        insert(AuditHead)
        .values(tenant_id=entry.tenant_id, seq=0, row_hash=GENESIS)
        .on_conflict_do_nothing(index_elements=["tenant_id"])
    )
    locked = select(AuditHead).where(AuditHead.tenant_id == entry.tenant_id)
    head = (await session.execute(locked.with_for_update())).scalar_one()
    row = next_row(entry, head.seq + 1, head.row_hash, now)
    values = _values(row)
    values["rules"] = list(row.rules)
    session.add(AuditEvent(**values))
    head.seq, head.row_hash = row.seq, row.row_hash
    await session.flush()
    return row


class SqlAuditLog:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], clock: Callable[[], datetime] = _now
    ) -> None:
        self._sessions = sessions
        self._clock = clock

    async def append(self, entry: AuditEntry) -> AuditRow:
        async with self._sessions.begin() as session:
            return await append_in_session(session, entry, self._clock())

    async def rows(self, tenant_id: uuid.UUID) -> AsyncIterator[AuditRow]:
        async with self._sessions() as session:
            result = await session.stream_scalars(
                select(AuditEvent)
                .where(AuditEvent.tenant_id == tenant_id)
                .order_by(AuditEvent.seq)
                .execution_options(yield_per=500)
            )
            async for event in result:
                yield from_db(event)

    async def head(self, tenant_id: uuid.UUID) -> tuple[int, str]:
        async with self._sessions() as session:
            head = await session.get(AuditHead, tenant_id)
        return (head.seq, head.row_hash) if head is not None else (0, GENESIS)

    async def tenants(self) -> list[uuid.UUID]:
        async with self._sessions() as session:
            found = await session.scalars(select(AuditHead.tenant_id).where(AuditHead.seq > 0))
            return list(found)
