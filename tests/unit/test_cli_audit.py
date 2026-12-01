"""`doorway audit` with the database queries replaced by an in-memory chain (the SQL is an
integration test)."""

import dataclasses
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_doorway.audit import queries
from agent_doorway.audit.chain import AuditRow
from agent_doorway.audit.checkpoint import generate_keypair
from agent_doorway.audit.log import AuditEntry, MemoryAuditLog
from agent_doorway.cli import admin
from agent_doorway.cli.main import app
from agent_doorway.config import Settings, get_settings

runner = CliRunner()
TENANT = uuid.uuid4()
MARKER_HASH = "e" * 64


@pytest.fixture(autouse=True)
def fake_session(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fake_scope(_: Settings) -> AsyncIterator[Any]:
        yield object()

    monkeypatch.setattr(admin, "session_scope", fake_scope)


@pytest.fixture
def keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    key = tmp_path / "audit.pem"
    generate_keypair(key)
    monkeypatch.setenv("DOORWAY_AUDIT_SIGNING_KEY_FILE", str(key))
    monkeypatch.setenv("DOORWAY_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    get_settings.cache_clear()
    yield key
    get_settings.cache_clear()


@pytest.fixture
def no_keys() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def serve(monkeypatch: pytest.MonkeyPatch, rows: list[AuditRow]) -> None:
    async def fake_tenant_id(_: Any, slug: str) -> uuid.UUID:
        if slug != "acme":
            raise ValueError(f"No tenant {slug!r}.")
        return TENANT

    async def fake_rows(_: Any, tenant_id: uuid.UUID, task_id: str | None = None) -> Any:
        for row in rows:
            if task_id is None or row.task_id == task_id:
                yield row

    async def fake_head(_: Any, tenant_id: uuid.UUID) -> tuple[int, str]:
        return (rows[-1].seq, rows[-1].row_hash) if rows else (0, "0" * 64)

    monkeypatch.setattr(queries, "tenant_id", fake_tenant_id)
    monkeypatch.setattr(queries, "tenant_rows", fake_rows)
    monkeypatch.setattr(queries, "head", fake_head)


async def build(*entries: AuditEntry) -> list[AuditRow]:
    log = MemoryAuditLog()
    for entry in entries:
        await log.append(entry)
    return [row async for row in log.rows(TENANT)]


def rows_ok() -> list[AuditRow]:
    import anyio

    call = uuid.uuid4()
    return anyio.run(
        build,
        AuditEntry(
            tenant_id=TENANT,
            event="call.start",
            call_id=call,
            task_id="t-1",
            prompt_sha256="a" * 64,
        ),
        AuditEntry(
            tenant_id=TENANT,
            event="call.end",
            call_id=call,
            task_id="t-1",
            model="mock",
            input_tokens=4,
            output_tokens=7,
            cost_micros=18_000,
            prompt_sha256="a" * 64,
            response_sha256=MARKER_HASH,
        ),
        AuditEntry(tenant_id=TENANT, event="request.refused", status_code=403, rules=("models",)),
    )


def test_verify_ok_without_checkpoints_warns(
    monkeypatch: pytest.MonkeyPatch, no_keys: None
) -> None:
    serve(monkeypatch, rows_ok())
    result = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert result.exit_code == 0, result.output
    assert "3 rows, head seq 3" in result.stdout
    assert "a full rewrite can't be detected without checkpoints" in result.output
    assert result.stdout.strip().splitlines()[-1] == "OK"


def test_verify_exit_codes(monkeypatch: pytest.MonkeyPatch, keys: Path) -> None:
    rows = rows_ok()
    serve(monkeypatch, rows)
    assert runner.invoke(app, ["audit", "checkpoint", "--tenant", "acme"]).exit_code == 0
    ok = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert ok.exit_code == 0, ok.output
    assert "latest at seq 3" in ok.stdout

    rows[1] = dataclasses.replace(rows[1], output_tokens=1)
    tampered = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert tampered.exit_code == 1
    assert tampered.stdout.strip().splitlines()[-1] == "TAMPERED"


def test_verify_output_names_seq_and_kind(monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    rows = rows_ok()
    rows[1] = dataclasses.replace(rows[1], output_tokens=1)
    serve(monkeypatch, rows)
    result = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert "seq 2: hash_mismatch" in result.stdout


def test_unfinished_call_warns_strict_fails(monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    import anyio

    old = MemoryAuditLog(clock=lambda: datetime.now(UTC) - timedelta(hours=3))
    anyio.run(old.append, AuditEntry(tenant_id=TENANT, event="call.start", call_id=uuid.uuid4()))
    rows = list(old._chains[TENANT])
    serve(monkeypatch, rows)
    warned = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert warned.exit_code == 0
    assert "1 call started more than 3600 s ago has no end row" in warned.output
    strict = runner.invoke(app, ["audit", "verify", "--tenant", "acme", "--strict"])
    assert strict.exit_code == 1


def test_checkpoint_needs_a_key(monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    serve(monkeypatch, rows_ok())
    result = runner.invoke(app, ["audit", "checkpoint", "--tenant", "acme"])
    assert result.exit_code == 1
    assert "DOORWAY_AUDIT_SIGNING_KEY_FILE" in result.stderr


def test_unknown_tenant_exit_1(monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    serve(monkeypatch, rows_ok())
    result = runner.invoke(app, ["audit", "verify", "--tenant", "nope"])
    assert result.exit_code == 1
    assert "No tenant 'nope'." in result.stderr


def test_show_never_prints_hash_inputs(monkeypatch: pytest.MonkeyPatch, no_keys: None) -> None:
    serve(monkeypatch, rows_ok())
    result = runner.invoke(app, ["audit", "show", "--tenant", "acme", "--task-id", "t-1"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split()[:3] == ["SEQ", "TIME", "EVENT"]
    assert len(lines) == 3  # header + the two rows of task t-1
    assert "call.end" in lines[2] and "0.018000" in lines[2]
    assert MARKER_HASH[:12] in lines[2] and MARKER_HASH not in result.stdout  # short hashes


def test_keygen_if_missing(tmp_path: Path, no_keys: None) -> None:
    path = tmp_path / "k" / "audit.pem"
    first = runner.invoke(app, ["audit", "keygen", str(path)])
    assert first.exit_code == 0 and "key id" in first.stdout
    again = runner.invoke(app, ["audit", "keygen", str(path)])
    assert again.exit_code == 1
    kept = runner.invoke(app, ["audit", "keygen", str(path), "--if-missing"])
    assert kept.exit_code == 0 and "already exists" in kept.stdout


def test_show_columns_line_up_with_long_task_ids(
    monkeypatch: pytest.MonkeyPatch, no_keys: None
) -> None:
    rows = [dataclasses.replace(r, task_id="scenario-7-20261201T124658") for r in rows_ok()]
    serve(monkeypatch, rows)
    lines = runner.invoke(app, ["audit", "show", "--tenant", "acme"]).stdout.splitlines()
    task, model = lines[0].index("TASK"), lines[0].index("MODEL/TOOL")
    for line in lines[1:]:
        assert line[task:].startswith("scenario-7-20261201T124658")
        assert line[model - 2 : model] == "  "  # the next column starts in the same place


def test_checkpoint_written_during_verify_is_not_a_false_alarm(
    monkeypatch: pytest.MonkeyPatch, keys: Path
) -> None:
    # The gateway signs a new head while verify is still streaming rows (review, Important 1).
    from agent_doorway.audit.checkpoint import load_signing_key, write_checkpoint

    rows = rows_ok()
    serve(monkeypatch, rows)
    streamed = queries.tenant_rows

    async def rows_then_checkpoint(session: Any, tenant_id: uuid.UUID, task_id: Any = None) -> Any:
        async for row in streamed(session, tenant_id, task_id):
            yield row
        directory = Path(get_settings().checkpoint_dir or "")
        key = load_signing_key(keys)
        write_checkpoint(directory, key, TENANT, rows[-1].seq, rows[-1].row_hash, datetime.now(UTC))

    monkeypatch.setattr(queries, "tenant_rows", rows_then_checkpoint)
    result = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert result.exit_code == 0, result.output
    assert "TAMPERED" not in result.stdout


def test_checkpoints_without_public_key_say_not_checked(
    monkeypatch: pytest.MonkeyPatch, keys: Path
) -> None:
    serve(monkeypatch, rows_ok())
    assert runner.invoke(app, ["audit", "checkpoint", "--tenant", "acme"]).exit_code == 0
    monkeypatch.delenv("DOORWAY_AUDIT_SIGNING_KEY_FILE")  # verifying elsewhere, without the key
    get_settings.cache_clear()
    result = runner.invoke(app, ["audit", "verify", "--tenant", "acme"])
    assert "no signed checkpoints found" not in result.output
    assert "1 checkpoint was NOT checked" in result.output
    assert "DOORWAY_AUDIT_PUBLIC_KEY_FILE" in result.output
