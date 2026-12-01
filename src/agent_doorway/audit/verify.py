"""Verify one tenant's audit chain against its signed checkpoints: the one implementation the CLI
(`doorway audit verify`), the admin API and the console all use, so they always agree."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.audit import queries
from agent_doorway.audit.chain import ChainReport, ChainVerifier, Problem
from agent_doorway.audit.checkpoint import (
    check_against_checkpoints,
    load_public_key,
    public_path,
    read_checkpoints,
)
from agent_doorway.config import Settings


@dataclass
class VerifyResult:
    tenant_id: uuid.UUID
    report: ChainReport
    problems: list[Problem]  # the chain's and the checkpoints', in seq order
    checkpoints: int
    latest_checkpoint: int | None
    checkpoints_checked: bool  # False: none found, or no public key to check them with

    @property
    def tampered(self) -> bool:
        return bool(self.problems)


def _is_file(path: Path | None) -> bool:
    return path is not None and path.is_file()


def public_key_file(settings: Settings) -> Path | None:
    if settings.audit_public_key_file is not None:
        return settings.audit_public_key_file
    if settings.audit_signing_key_file is not None:
        return public_path(settings.audit_signing_key_file)
    return None


async def verify_tenant(
    session: AsyncSession,
    tenant_slug: str,
    *,
    checkpoint_dir: Path | None,
    public_key: Path | None,
    grace: timedelta,
    now: datetime,
) -> VerifyResult:
    found = await queries.tenant_id(session, tenant_slug)
    # Read once, before the rows: the gateway may sign a newer head while they stream, and a
    # checkpoint read afterwards would have no row hash to compare with (a false alarm).
    checkpoints = read_checkpoints(checkpoint_dir, found) if checkpoint_dir is not None else []
    wanted = {c.seq for c in checkpoints}
    verifier, hashes_at = ChainVerifier(), {}
    async for row in queries.tenant_rows(session, found):
        verifier.add(row)
        if row.seq in wanted:
            hashes_at[row.seq] = row.row_hash
    report = verifier.finish(now=now, grace=grace)
    problems = list(report.problems)
    checked = bool(checkpoints) and _is_file(public_key)
    if checked and public_key is not None:
        problems += check_against_checkpoints(
            found, report, hashes_at, checkpoints, load_public_key(public_key)
        )
    return VerifyResult(
        tenant_id=found,
        report=report,
        problems=sorted(problems, key=lambda p: p.seq),
        checkpoints=len(checkpoints),
        latest_checkpoint=checkpoints[-1].seq if checkpoints else None,
        checkpoints_checked=checked,
    )
