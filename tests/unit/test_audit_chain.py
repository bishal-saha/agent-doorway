"""The audit hash chain as pure functions: encoding, row hashes, and what verification reports."""

import dataclasses
import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent_doorway.audit.chain import (
    GENESIS,
    AuditRow,
    canonical_json,
    row_hash,
    verify_chain,
)

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
T0 = datetime(2026, 12, 1, 12, 0, 0, 123456, tzinfo=UTC)
NOW = T0 + timedelta(seconds=10)
GRACE = timedelta(hours=1)


def chain(*rows: AuditRow) -> list[AuditRow]:
    """Link rows as the log would: seq from 1, each holding the previous row's hash."""
    linked, prev = [], GENESIS
    for seq, row in enumerate(rows, start=1):
        row = dataclasses.replace(row, seq=seq, prev_hash=prev, row_hash="")
        row = dataclasses.replace(row, row_hash=row_hash(prev, row))
        linked.append(row)
        prev = row.row_hash
    return linked


def row(event: str = "request.refused", **fields: object) -> AuditRow:
    values: dict[str, object] = {
        "id": uuid.uuid4(),
        "tenant_id": TENANT,
        "seq": 0,
        "created_at": T0,
        "event": event,
    }
    values.update(fields)
    return AuditRow(**values)  # type: ignore[arg-type]


def test_canonical_json_is_stable() -> None:
    r = row(rules=("b.rule", "a.rule"), call_id=uuid.UUID("ABCDEF00-0000-0000-0000-000000000000"))
    first, second = canonical_json(r), canonical_json(dataclasses.replace(r))
    assert first == second
    data = json.loads(first)
    assert b" " not in first.replace(b'"request.refused"', b"")
    assert list(data) == sorted(data)
    assert "row_hash" not in data
    assert data["created_at"] == "2026-12-01T12:00:00.123456Z"
    assert data["call_id"] == "abcdef00-0000-0000-0000-000000000000"
    assert data["rules"] == ["a.rule", "b.rule"]


def test_canonical_json_refuses_floats() -> None:
    with pytest.raises(TypeError):
        canonical_json(row(cost_micros=1.5))  # type: ignore[arg-type]


def test_canonical_json_refuses_naive_time() -> None:
    with pytest.raises(ValueError):
        canonical_json(row(created_at=datetime(2026, 12, 1, 12, 0)))


def test_time_in_another_zone_is_written_as_utc() -> None:
    ist = T0.astimezone(ZoneInfo("Asia/Kolkata"))
    r = row()
    assert canonical_json(dataclasses.replace(r, created_at=ist)) == canonical_json(r)


CHANGES: dict[str, object] = {
    "id": uuid.uuid4(),
    "tenant_id": uuid.uuid4(),
    "seq": 7,
    "created_at": T0 + timedelta(microseconds=1),
    "event": "call.end",
    "call_id": uuid.uuid4(),
    "team_id": uuid.uuid4(),
    "key_prefix": "dk_live_ab",
    "task_id": "t-1",
    "requested_model": "fast",
    "provider": "mock",
    "model": "mock",
    "attempts": 2,
    "fallback": True,
    "input_tokens": 4,
    "output_tokens": 7,
    "cost_micros": 18000,
    "latency_ms": 12,
    "status_code": 200,
    "action": "block",
    "rules": ("models.not_allowed",),
    "tool": "orders__lookup",
    "server": "orders",
    "prompt_sha256": "a" * 64,
    "response_sha256": "b" * 64,
    "detail": "count=3",
    "prev_hash": "c" * 64,
}


def test_every_field_is_covered_by_the_test_below() -> None:
    names = {f.name for f in dataclasses.fields(AuditRow)} - {"row_hash"}
    assert names == set(CHANGES)


@pytest.mark.parametrize("field", sorted(CHANGES))
def test_row_hash_changes_with_any_field(field: str) -> None:
    base = row()
    changed = dataclasses.replace(base, **{field: CHANGES[field]})
    prev = base.prev_hash
    assert row_hash(prev, base) != row_hash(changed.prev_hash, changed)


def test_row_hash_depends_on_prev_hash() -> None:
    r = row()
    assert row_hash(GENESIS, r) != row_hash("f" * 64, r)


def test_good_chain_ok() -> None:
    report = verify_chain(chain(*(row() for _ in range(5))), now=NOW, grace=GRACE)
    assert report.ok
    assert report.rows == 5
    assert report.head_seq == 5
    assert report.problems == []


def test_empty_chain_ok() -> None:
    report = verify_chain([], now=NOW, grace=GRACE)
    assert report.ok
    assert (report.rows, report.head_seq, report.head_hash) == (0, 0, GENESIS)


def test_edited_row_is_hash_mismatch() -> None:
    rows = chain(*(row() for _ in range(5)))
    rows[2] = dataclasses.replace(rows[2], output_tokens=999)
    report = verify_chain(rows, now=NOW, grace=GRACE)
    assert not report.ok
    assert [(p.seq, p.kind) for p in report.problems] == [(3, "hash_mismatch")]


def test_deleted_row_is_seq_gap() -> None:
    rows = chain(*(row() for _ in range(5)))
    del rows[1]
    report = verify_chain(rows, now=NOW, grace=GRACE)
    assert [(p.seq, p.kind) for p in report.problems] == [(3, "seq_gap")]


def test_deleted_first_row_is_seq_gap() -> None:
    rows = chain(*(row() for _ in range(3)))[1:]
    report = verify_chain(rows, now=NOW, grace=GRACE)
    assert [(p.seq, p.kind) for p in report.problems] == [(2, "seq_gap")]


def test_relinked_row_is_link_broken() -> None:
    rows = chain(*(row() for _ in range(4)))
    # An attacker re-points row 3 at a made-up predecessor and recomputes its own hash.
    relinked = dataclasses.replace(rows[2], prev_hash="d" * 64)
    rows[2] = dataclasses.replace(relinked, row_hash=row_hash(relinked.prev_hash, relinked))
    report = verify_chain(rows, now=NOW, grace=GRACE)
    kinds = [(p.seq, p.kind) for p in report.problems]
    assert (3, "link_broken") in kinds
    assert all(kind != "hash_mismatch" or seq != 3 for seq, kind in kinds)


def test_unfinished_call_only_after_grace() -> None:
    call = uuid.uuid4()
    rows = chain(row("call.start", call_id=call))
    fresh = verify_chain(rows, now=T0 + timedelta(seconds=10), grace=GRACE)
    assert fresh.unfinished == []
    old = verify_chain(rows, now=T0 + timedelta(hours=2), grace=GRACE)
    assert old.unfinished == [call]
    assert old.ok


def test_finished_call_is_not_unfinished() -> None:
    call, tool_call = uuid.uuid4(), uuid.uuid4()
    rows = chain(
        row("call.start", call_id=call),
        row("tool.start", call_id=tool_call),
        row("tool.end", call_id=tool_call),
        row("call.end", call_id=call),
    )
    report = verify_chain(rows, now=T0 + timedelta(days=1), grace=GRACE)
    assert report.unfinished == []


def test_end_without_start_is_not_a_problem() -> None:
    # Verification can be run over a slice of a chain whose start rows came earlier.
    rows = chain(row("call.end", call_id=uuid.uuid4()))
    report = verify_chain(rows, now=NOW, grace=GRACE)
    assert report.ok
    assert report.unfinished == []
