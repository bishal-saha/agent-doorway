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


# ---- every call through the API is recorded -------------------------------------------------

from collections.abc import AsyncIterator, Callable  # noqa: E402
from typing import Any  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from agent_doorway.api.metering import record_stream  # noqa: E402
from agent_doorway.auth.principal import Principal  # noqa: E402
from agent_doorway.metering.prices import load_prices  # noqa: E402
from agent_doorway.providers.base import (  # noqa: E402
    StreamEnd,
    StreamEvent,
    TextDelta,
    Usage,
)
from agent_doorway.providers.mock import MockProvider  # noqa: E402
from agent_doorway.providers.router import ProviderRouter  # noqa: E402

CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
MakeClient = Callable[..., TestClient]


def body(path: str, model: str = "mock", **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "where is my order"}],
        **extra,
    }
    if path == MESSAGES:
        payload["max_tokens"] = 50
    return payload


def events_of(client: TestClient) -> list[UsageEvent]:
    events: list[UsageEvent] = client.app.state.usage.events  # type: ignore[attr-defined]
    return events


@pytest.mark.parametrize("path", [CHAT, MESSAGES])
def test_json_call_recorded_with_cost_and_headers(
    client: TestClient, auth_headers: dict[str, str], path: str, test_principal: Principal
) -> None:
    headers = {**auth_headers, "X-Task-Id": "ticket-42"}
    response = client.post(path, json=body(path), headers=headers)
    assert response.status_code == 200
    [recorded] = events_of(client)
    assert (recorded.tenant_id, recorded.team_id, recorded.key_id) == (
        test_principal.tenant_id,
        test_principal.team_id,
        test_principal.key_id,
    )
    assert (recorded.task_id, recorded.model, recorded.status, recorded.streamed) == (
        "ticket-42",
        "mock",
        "complete",
        False,
    )
    # mock demo prices: 1000 / 2000 USD per MTok; "where is my order" -> 4 in, 7 out
    assert (recorded.input_tokens, recorded.output_tokens) == (4, 7)
    assert recorded.cost_micros == 4 * 1000 + 7 * 2000
    assert response.headers["x-doorway-cost"] == "0.018000"
    assert response.headers["x-doorway-task-id"] == "ticket-42"
    assert recorded.price_version == load_prices(None).version


def test_price_by_routed_model(make_client: MakeClient, auth_headers: dict[str, str]) -> None:
    router = ProviderRouter({"mock": MockProvider()}, routes={"smart": ["mock-error-503", "mock"]})
    client = make_client(router)
    assert client.post(CHAT, json=body(CHAT, "smart"), headers=auth_headers).status_code == 200
    [recorded] = events_of(client)
    assert (recorded.requested_model, recorded.model) == ("smart", "mock")


@pytest.mark.parametrize("path", [CHAT, MESSAGES])
def test_stream_complete_recorded_once(
    client: TestClient, auth_headers: dict[str, str], path: str
) -> None:
    response = client.post(path, json=body(path, stream=True), headers=auth_headers)
    assert response.status_code == 200
    [recorded] = events_of(client)
    assert (recorded.status, recorded.streamed, recorded.output_tokens) == ("complete", True, 7)
    assert recorded.cost_micros == 18_000
    assert "x-doorway-cost" not in response.headers  # only known at the end of a stream


@pytest.mark.parametrize("path", [CHAT, MESSAGES])
def test_stream_provider_error_records_incomplete(
    client: TestClient, auth_headers: dict[str, str], path: str
) -> None:
    client.post(path, json=body(path, "mock-cut", stream=True), headers=auth_headers)
    [recorded] = events_of(client)
    assert recorded.status == "incomplete"
    assert recorded.cost_micros is None and recorded.output_tokens is None


async def test_stream_disconnect_records_incomplete_once() -> None:
    # A client that goes away: the server closes the stream generator (aclose) part-way.
    recorder = MemoryUsageRecorder()

    async def upstream() -> AsyncIterator[StreamEvent]:
        yield TextDelta("one")
        yield TextDelta(" two")
        yield StreamEnd("end_turn", Usage(3, 2))

    wrapped = record_stream(
        upstream(),  # type: ignore[arg-type]
        recorder=recorder,
        build=lambda usage, status, _: event(
            status=status, input_tokens=usage and usage.input_tokens
        ),
    )
    assert await anext(wrapped) == TextDelta("one")
    await wrapped.aclose()
    await wrapped.aclose()  # closing twice must not record twice
    assert [e.status for e in recorder.events] == ["incomplete"]


async def test_stream_record_after_end_is_complete_with_usage() -> None:
    recorder = MemoryUsageRecorder()

    async def upstream() -> AsyncIterator[StreamEvent]:
        yield TextDelta("one")
        yield StreamEnd("end_turn", Usage(3, 2))

    seen: list[Any] = []

    def build(usage: Usage | None, status: str, _: int | None) -> UsageEvent:
        seen.append(usage)
        return event(status=status)

    wrapped = record_stream(upstream(), recorder=recorder, build=build)  # type: ignore[arg-type]
    assert [e async for e in wrapped][-1] == StreamEnd("end_turn", Usage(3, 2))
    assert [e.status for e in recorder.events] == ["complete"]
    assert seen == [Usage(3, 2)]


def test_output_blocked_stream_records_incomplete(
    make_client: MakeClient, auth_headers: dict[str, str]
) -> None:
    from agent_doorway.providers.base import ToolCall, ToolCallEvent

    class BadCall(MockProvider):
        async def stream(self, request: Any) -> AsyncIterator[StreamEvent]:
            yield ToolCallEvent(ToolCall("c1", "undeclared", {}))
            yield StreamEnd("tool_use", Usage(1, 1))

    client = make_client(ProviderRouter({"mock": BadCall()}))
    schema = {"type": "object"}
    payload = body(
        CHAT,
        stream=True,
        tools=[{"type": "function", "function": {"name": "t", "parameters": schema}}],
    )
    client.post(CHAT, json=payload, headers=auth_headers)
    assert [e.status for e in events_of(client)] == ["incomplete"]


@pytest.mark.parametrize("bad", ["", "x" * 129, "has space", "semi;colon", "slash/no"])
def test_bad_task_id_400(client: TestClient, auth_headers: dict[str, str], bad: str) -> None:
    response = client.post(CHAT, json=body(CHAT), headers={**auth_headers, "X-Task-Id": bad})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "X-Task-Id: use 1-128 letters, digits, '.', '_', ':' or '-'."
    )
    assert events_of(client) == []


def test_no_budget_unpriced_allowed_cost_null(
    make_client: MakeClient, auth_headers: dict[str, str], tmp_path: Any
) -> None:
    prices = tmp_path / "prices.yaml"
    prices.write_text('version: "empty"\nmodels: {}\n')
    client = make_client(prices_file=prices)
    response = client.post(CHAT, json=body(CHAT), headers=auth_headers)
    assert response.status_code == 200
    [recorded] = events_of(client)
    assert recorded.cost_micros is None and recorded.price_version == "empty"
    assert "x-doorway-cost" not in response.headers


def test_recorder_failure_does_not_fail_request(
    make_client: MakeClient, auth_headers: dict[str, str]
) -> None:
    client = make_client(usage_recorder=FailOpenRecorder(Broken()))
    assert client.post(CHAT, json=body(CHAT), headers=auth_headers).status_code == 200
    assert client.post(CHAT, json=body(CHAT, stream=True), headers=auth_headers).status_code == 200


def test_logs_have_no_prompt_text_with_metering(
    client: TestClient, auth_headers: dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="agent_doorway")
    client.post(CHAT, json=body(CHAT), headers={**auth_headers, "X-Task-Id": "t-1"})
    assert "where is my order" not in caplog.text


async def test_stream_record_survives_failing_close() -> None:
    # Tearing down the upstream after a disconnect can raise; the call must still be recorded.
    recorder = MemoryUsageRecorder()

    class Upstream:
        def __aiter__(self) -> "Upstream":
            return self

        async def __anext__(self) -> StreamEvent:
            return TextDelta("one")

        async def aclose(self) -> None:
            raise OSError("connection reset while closing")

    wrapped = record_stream(
        Upstream(),
        recorder=recorder,
        build=lambda usage, status, _: event(status=status),
    )
    assert await anext(wrapped) == TextDelta("one")
    with pytest.raises(OSError):
        await wrapped.aclose()
    assert [e.status for e in recorder.events] == ["incomplete"]
