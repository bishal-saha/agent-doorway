"""Usage recorders: what is kept per call, and that a failing store never fails a request."""

import logging
import uuid

import pytest

from agent_doorway.metering.usage import FailOpenRecorder, MemoryUsageRecorder, UsageEvent

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def event(**overrides: object) -> UsageEvent:
    values: dict[str, object] = {
        "tenant_id": uuid.uuid4(),
        "team_id": uuid.uuid4(),
        "key_id": uuid.uuid4(),
        "task_id": "ticket-42",
        "provider": "mock",
        "requested_model": "smart",
        "model": "mock",
        "input_tokens": 4,
        "output_tokens": 7,
        "cost_micros": 18_000,
        "price_version": "2026-12-01",
        "status": "complete",
        "streamed": False,
    }
    values.update(overrides)
    return UsageEvent(**values)  # type: ignore[arg-type]


async def test_memory_recorder_keeps_events() -> None:
    recorder = MemoryUsageRecorder()
    first, second = event(), event(status="incomplete", input_tokens=None, cost_micros=None)
    await recorder.record(first)
    await recorder.record(second)
    assert recorder.events == [first, second]


class Broken:
    async def record(self, event: UsageEvent) -> None:
        raise OSError("database unreachable")


async def test_fail_open_recorder_never_raises_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="agent_doorway")
    recorder = FailOpenRecorder(Broken())
    for _ in range(3):
        await recorder.record(event())
    warnings = [r for r in caplog.records if "usage record not saved" in r.getMessage()]
    assert len(warnings) == 1  # at most once a minute
