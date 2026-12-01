"""Signed checkpoints: a hash chain alone can't tell a full rewrite (every hash recomputed) from the
real thing. A checkpoint, signed with a key the database never sees, can."""

import dataclasses
import json
import stat
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agent_doorway.audit.chain import AuditRow, ChainVerifier, row_hash, verify_chain
from agent_doorway.audit.checkpoint import (
    check_against_checkpoints,
    checkpoint_loop,
    generate_keypair,
    load_public_key,
    load_signing_key,
    read_checkpoints,
    write_checkpoint,
)
from agent_doorway.audit.log import AuditEntry, MemoryAuditLog

pytestmark = pytest.mark.anyio
TENANT = uuid.uuid4()
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GRACE = timedelta(hours=1)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def key_path(tmp_path: Path) -> Path:
    path = tmp_path / "keys" / "audit.pem"
    generate_keypair(path)
    return path


async def filled_log(rows: int = 5) -> MemoryAuditLog:
    log = MemoryAuditLog()
    for _ in range(rows):
        await log.append(AuditEntry(tenant_id=TENANT, event="request.refused", status_code=403))
    return log


async def rows_of(log: MemoryAuditLog) -> list[AuditRow]:
    return [row async for row in log.rows(TENANT)]


def problems(rows: list[AuditRow], key_path: Path, directory: Path) -> list[tuple[int, str]]:
    checkpoints = read_checkpoints(directory, TENANT)
    report = verify_chain(rows, now=NOW, grace=GRACE)
    hashes = {row.seq: row.row_hash for row in rows}
    extra = check_against_checkpoints(
        TENANT, report, hashes, checkpoints, load_public_key(key_path.with_suffix(".pem.pub"))
    )
    return [(p.seq, p.kind) for p in report.problems + extra]


def test_keygen_writes_0600_and_pub(tmp_path: Path) -> None:
    path = tmp_path / "audit.pem"
    key_id = generate_keypair(path)
    assert len(key_id) == 16
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.with_suffix(".pem.pub").exists()
    assert b"PRIVATE KEY" in path.read_bytes()
    assert b"PRIVATE" not in path.with_suffix(".pem.pub").read_bytes()
    with pytest.raises(FileExistsError):
        generate_keypair(path)  # never overwrite a signing key


async def test_checkpoint_round_trip_verifies(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    seq, head = await log.head(TENANT)
    written = write_checkpoint(tmp_path, load_signing_key(key_path), TENANT, seq, head, NOW)
    assert written is not None and written.seq == 5
    assert problems(await rows_of(log), key_path, tmp_path) == []


async def test_checkpoint_skipped_when_head_unchanged(key_path: Path, tmp_path: Path) -> None:
    key = load_signing_key(key_path)
    log = await filled_log()
    seq, head = await log.head(TENANT)
    assert write_checkpoint(tmp_path, key, TENANT, seq, head, NOW) is not None
    assert write_checkpoint(tmp_path, key, TENANT, seq, head, NOW) is None
    assert write_checkpoint(tmp_path, key, TENANT, 0, "0" * 64, NOW) is None  # empty chain
    assert len(read_checkpoints(tmp_path, TENANT)) == 1


async def test_edited_checkpoint_line_bad_signature(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, load_signing_key(key_path), TENANT, seq, head, NOW)
    path = tmp_path / f"{TENANT}.jsonl"
    line = json.loads(path.read_text())
    line["seq"] = 3  # moved back, to hide the last two rows
    path.write_text(json.dumps(line) + "\n")
    assert (3, "bad_signature") in problems(await rows_of(log), key_path, tmp_path)


async def test_garbled_checkpoint_line_bad_signature(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    (tmp_path / f"{TENANT}.jsonl").write_text("not json\n")
    assert [kind for _, kind in problems(await rows_of(log), key_path, tmp_path)] == [
        "bad_signature"
    ]


async def test_checkpoint_signed_by_another_key_is_bad(key_path: Path, tmp_path: Path) -> None:
    other = tmp_path / "other.pem"
    generate_keypair(other)
    log = await filled_log()
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, load_signing_key(other), TENANT, seq, head, NOW)
    assert (5, "bad_signature") in problems(await rows_of(log), key_path, tmp_path)


async def test_rewrite_detected_by_checkpoint(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, load_signing_key(key_path), TENANT, seq, head, NOW)
    # Edit row 2, then recompute every hash after it: the chain alone looks perfect.
    rows, prev = [], "0" * 64
    for row in await rows_of(log):
        if row.seq == 2:
            row = dataclasses.replace(row, status_code=200)
        row = dataclasses.replace(row, prev_hash=prev, row_hash="")
        row = dataclasses.replace(row, row_hash=row_hash(prev, row))
        rows.append(row)
        prev = row.row_hash
    assert verify_chain(rows, now=NOW, grace=GRACE).ok
    assert problems(rows, key_path, tmp_path) == [(5, "checkpoint_mismatch")]


async def test_truncated_after_checkpoint(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, load_signing_key(key_path), TENANT, seq, head, NOW)
    rows = (await rows_of(log))[:3]
    assert problems(rows, key_path, tmp_path) == [(5, "truncated")]


async def test_checkpoint_for_another_tenant_is_bad(key_path: Path, tmp_path: Path) -> None:
    log = await filled_log()
    seq, head = await log.head(TENANT)
    other = uuid.uuid4()
    write_checkpoint(tmp_path, load_signing_key(key_path), other, seq, head, NOW)
    (tmp_path / f"{other}.jsonl").rename(tmp_path / f"{TENANT}.jsonl")  # a copied file
    assert (5, "bad_signature") in problems(await rows_of(log), key_path, tmp_path)


def test_verifier_streams_like_verify_chain() -> None:
    verifier = ChainVerifier()
    assert verifier.finish(now=NOW, grace=GRACE).ok


async def test_loop_writes_for_every_tenant(key_path: Path, tmp_path: Path) -> None:
    import anyio

    log = await filled_log(2)
    other = uuid.uuid4()
    await log.append(AuditEntry(tenant_id=other, event="request.refused"))
    with anyio.move_on_after(0.3):
        await checkpoint_loop(log, tmp_path, load_signing_key(key_path), interval=0.05)
    assert read_checkpoints(tmp_path, TENANT)[-1].seq == 2
    assert read_checkpoints(tmp_path, other)[-1].seq == 1
    assert len(read_checkpoints(tmp_path, TENANT)) == 1  # head unchanged: no repeats


def test_gateway_signs_heads_while_running(
    key_path: Path, tmp_path: Path, make_client: Any, auth_headers: dict[str, str]
) -> None:
    import time

    log = MemoryAuditLog()
    directory = tmp_path / "checkpoints"
    client = make_client(
        audit=log,
        audit_signing_key_file=key_path,
        checkpoint_dir=directory,
        checkpoint_interval_seconds=0.05,
    )
    with client:  # runs the lifespan, and with it the checkpoint loop
        body = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}
        assert (
            client.post("/v1/chat/completions", json=body, headers=auth_headers).status_code == 200
        )
        tenant = next(iter(log._chains))
        deadline = time.monotonic() + 3
        while not read_checkpoints(directory, tenant) and time.monotonic() < deadline:
            time.sleep(0.05)
    assert read_checkpoints(directory, tenant)[-1].seq == 2


async def test_torn_last_line_is_not_tampering(key_path: Path, tmp_path: Path) -> None:
    # A crash mid-write leaves a line without its newline; readers skip it (it may also be a
    # write in progress) and the next append drops it (review, re-graded Important).
    key = load_signing_key(key_path)
    log = await filled_log(3)
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, key, TENANT, seq, head, NOW)
    path = tmp_path / f"{TENANT}.jsonl"
    with path.open("a") as handle:
        handle.write('{"tenant_id": "half a li')
    assert len(read_checkpoints(tmp_path, TENANT)) == 1
    assert problems(await rows_of(log), key_path, tmp_path) == []
    await log.append(AuditEntry(tenant_id=TENANT, event="request.refused"))
    seq, head = await log.head(TENANT)
    write_checkpoint(tmp_path, key, TENANT, seq, head, NOW)
    assert [c.seq for c in read_checkpoints(tmp_path, TENANT)] == [3, 4]
    assert problems(await rows_of(log), key_path, tmp_path) == []
