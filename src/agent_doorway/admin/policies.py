"""Tenant policies over the admin API and the CLI: read, validate, apply (ADR 0011).

Apply validates first (a bad policy changes nothing), records ``admin.policy_applied`` with the
policy's sha256 in the tenant's audit chain, then replaces ``<policy dir>/<tenant>.yaml``
atomically (a temporary file in the same directory, then ``os.replace``). The gateway's hot
reload picks it up. The file write happens inside the transaction: if it fails, the audit row
rolls back with it. One gateway replica, or a shared policy directory, is assumed (ADR 0011).
"""

import contextlib
import hashlib
import os
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin.service import AdminError, Conflict, validate_slug
from agent_doorway.audit import queries
from agent_doorway.audit.log import AuditEntry, AuditUnavailable, append_in_session
from agent_doorway.policy.model import PolicyError, parse_policy

if TYPE_CHECKING:
    from agent_doorway.admin.admin_keys import AdminPrincipal


def policy_path(policy_dir: Path, tenant: str) -> Path:
    """Only a valid slug names a file, so nothing can be written outside the directory."""
    try:
        return policy_dir / f"{validate_slug(tenant)}.yaml"
    except ValueError as error:
        raise AdminError(str(error)) from None


def get_policy_text(policy_dir: Path | None, tenant: str) -> str | None:
    if policy_dir is None:
        return None
    path = policy_path(policy_dir, tenant)
    return path.read_text() if path.is_file() else None


def validate_policy(text: str, tenant: str) -> list[str]:
    """Problems as messages that name the place, never the value (see PolicyError)."""
    try:
        parse_policy(text, f"{tenant}.yaml")
    except PolicyError as error:
        return [error.message]
    return []


async def _tenant_id(session: AsyncSession, slug: str) -> uuid.UUID:
    return await queries.tenant_id(session, slug)


async def apply_policy(
    session: AsyncSession,
    policy_dir: Path | None,
    tenant: str,
    text: str,
    actor: "AdminPrincipal",
    now: datetime,
) -> str:
    if policy_dir is None:
        raise Conflict("this gateway has no policy directory (DOORWAY_POLICY_DIR)")
    path = policy_path(policy_dir, tenant)  # AdminError for a bad slug
    errors = validate_policy(text, tenant)
    if errors:
        raise AdminError("; ".join(errors))
    tenant_id = await _tenant_id(session, tenant)  # NotFound for an unknown tenant
    digest = hashlib.sha256(text.encode()).hexdigest()
    entry = AuditEntry(
        tenant_id=tenant_id,
        event="admin.policy_applied",
        key_prefix=actor.prefix,
        detail=f"policy sha256={digest}",
    )
    try:
        await append_in_session(session, entry, now)
    except Exception as error:
        raise AuditUnavailable(type(error).__name__) from error
    handle, temporary = tempfile.mkstemp(dir=policy_dir, prefix=".apply-", suffix=".yaml")
    try:
        with os.fdopen(handle, "w") as out:
            out.write(text)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return digest
