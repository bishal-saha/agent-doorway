"""Usage events and where they are kept.

Recording must never fail the call it describes: the client already has (or is getting) its
answer. ``FailOpenRecorder`` turns a storage failure into a warning, at most once a minute
(ADR 0004's stance, applied to bookkeeping). Budgets don't depend on this path being perfect:
their spend falls back to the database sum (``metering/spend.py``).
"""

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.db.models import UsageRecord

log = logging.getLogger(__name__)

UsageStatus = Literal["complete", "incomplete"]


@dataclass(frozen=True)
class UsageEvent:
    tenant_id: uuid.UUID
    team_id: uuid.UUID
    key_id: uuid.UUID
    task_id: str | None
    provider: str
    requested_model: str  # what the client asked for (maybe an alias)
    model: str  # the model that answered, the one that is priced
    input_tokens: int | None
    output_tokens: int | None
    cost_micros: int | None  # null when the model has no price, or the usage is unknown
    price_version: str | None
    status: UsageStatus
    streamed: bool


class UsageRecorder(Protocol):
    async def record(self, event: UsageEvent) -> None: ...


class MemoryUsageRecorder:
    """For tests and single-process demos."""

    def __init__(self) -> None:
        self.events: list[UsageEvent] = []

    async def record(self, event: UsageEvent) -> None:
        self.events.append(event)


class SqlUsageRecorder:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def record(self, event: UsageEvent) -> None:
        async with self._sessions.begin() as session:
            session.add(UsageRecord(**asdict(event)))


class FailOpenRecorder:
    def __init__(
        self,
        inner: UsageRecorder,
        clock: Callable[[], float] = time.monotonic,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        self._inner = inner
        self._clock = clock
        self._on_failure = on_failure  # e.g. a metrics counter
        self._warned_at = float("-inf")

    async def record(self, event: UsageEvent) -> None:
        try:
            await self._inner.record(event)
        except Exception as error:  # bookkeeping must never fail the call
            if self._on_failure is not None:
                self._on_failure()
            now = self._clock()
            if now - self._warned_at >= 60:
                self._warned_at = now
                log.warning(
                    "usage record not saved (%s); the call went ahead", type(error).__name__
                )
