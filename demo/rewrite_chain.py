"""Scenario 6 helper: what someone with full database access could do after editing a row.

Recomputes every hash of one tenant's chain (and its head), so the chain alone looks intact again.
It runs as a superuser with triggers off (``session_replication_role = replica``), which is how the
append-only trigger is bypassed. Only the signed checkpoint, whose key never enters Postgres, can
still tell: ``doorway audit verify`` reports ``checkpoint_mismatch``.

    docker compose exec -T gateway python - <tenant-slug> < demo/rewrite_chain.py
"""

import asyncio
import dataclasses
import sys

from sqlalchemy import text, update

from agent_doorway.audit import queries
from agent_doorway.audit.chain import GENESIS, row_hash
from agent_doorway.config import get_settings
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.models import AuditEvent, AuditHead


async def main(slug: str) -> None:
    engine = make_engine(get_settings().database_url)
    sessions = make_sessionmaker(engine)
    try:
        async with sessions() as session:
            tenant = await queries.tenant_id(session, slug)
            rows = [row async for row in queries.tenant_rows(session, tenant)]
        prev, fixed = GENESIS, []
        for row in rows:
            row = dataclasses.replace(row, prev_hash=prev, row_hash="")
            row = dataclasses.replace(row, row_hash=row_hash(prev, row))
            fixed.append(row)
            prev = row.row_hash
        async with sessions.begin() as session:
            await session.execute(text("SET LOCAL session_replication_role = replica"))
            for row in fixed:
                await session.execute(
                    update(AuditEvent)
                    .where(AuditEvent.id == row.id)
                    .values(prev_hash=row.prev_hash, row_hash=row.row_hash)
                )
            await session.execute(
                update(AuditHead).where(AuditHead.tenant_id == tenant).values(row_hash=prev)
            )
    finally:
        await engine.dispose()
    print(f"  recomputed {len(fixed)} row hashes for tenant {slug}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
