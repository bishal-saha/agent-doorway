"""The audit log in memory, and the 2-second bound that turns a slow or failing store into
``AuditUnavailable`` (the request path refuses the call then: fail closed)."""

import dataclasses
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import anyio
import pytest

from agent_doorway.audit.chain import GENESIS, AuditRow, verify_chain
from agent_doorway.audit.log import (
    AuditEntry,
    AuditUnavailable,
    MemoryAuditLog,
    append_bounded,
)

pytestmark = pytest.mark.anyio
TENANT = uuid.uuid4()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def entry(tenant: uuid.UUID = TENANT, **fields: object) -> AuditEntry:
    return AuditEntry(tenant_id=tenant, event="request.refused", **fields)  # type: ignore[arg-type]


async def collect(rows: AsyncIterator[AuditRow]) -> list[AuditRow]:
    return [row async for row in rows]


def test_entry_is_a_row_without_the_chain_fields() -> None:
    row_fields = {f.name for f in dataclasses.fields(AuditRow)}
    entry_fields = {f.name for f in dataclasses.fields(AuditEntry)}
    assert entry_fields == row_fields - {"id", "seq", "created_at", "prev_hash", "row_hash"}


async def test_memory_append_links_rows() -> None:
    log = MemoryAuditLog()
    first = await log.append(entry(rules=("a",)))
    second = await log.append(entry())
    assert (first.seq, first.prev_hash) == (1, GENESIS)
    assert (second.seq, second.prev_hash) == (2, first.row_hash)
    assert first.rules == ("a",)
    rows = await collect(log.rows(TENANT))
    assert verify_chain(rows, now=datetime.now(UTC), grace=timedelta(hours=1)).ok
    assert await log.head(TENANT) == (2, second.row_hash)


async def test_memory_tenants_have_separate_chains() -> None:
    log = MemoryAuditLog()
    other = uuid.uuid4()
    await log.append(entry())
    row = await log.append(entry(other))
    assert row.seq == 1
    assert await log.head(uuid.uuid4()) == (0, GENESIS)


class SlowLog(MemoryAuditLog):
    async def append(self, entry: AuditEntry) -> AuditRow:
        await anyio.sleep(3)
        return await super().append(entry)


class BrokenLog(MemoryAuditLog):
    async def append(self, entry: AuditEntry) -> AuditRow:
        raise ConnectionError("database gone")


async def test_append_bounded_times_out_as_unavailable() -> None:
    started = time.monotonic()
    with pytest.raises(AuditUnavailable):
        await append_bounded(SlowLog(), entry())
    assert time.monotonic() - started < 2.5


async def test_append_error_is_unavailable() -> None:
    with pytest.raises(AuditUnavailable) as caught:
        await append_bounded(BrokenLog(), entry())
    assert isinstance(caught.value.__cause__, ConnectionError)


async def test_append_bounded_returns_the_row() -> None:
    row = await append_bounded(MemoryAuditLog(), entry())
    assert row.seq == 1


async def test_overlong_and_nul_values_are_clamped() -> None:
    # Client-supplied values must not make the database refuse the row, which fail-closed would
    # turn into a false "audit down" 503 (review, re-graded Important).
    log = MemoryAuditLog()
    row = await log.append(
        entry(requested_model="m" * 300, tool="bad\x00tool", task_id="t", rules=("r" * 150,))
    )
    assert row.requested_model is not None and len(row.requested_model) == 200
    assert row.tool == "bad�tool"
    assert row.rules == ("r" * 100,)
