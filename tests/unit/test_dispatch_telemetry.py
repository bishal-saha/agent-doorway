"""Provider attempt spans (one per attempt, retries as siblings) and the reliability metrics."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import generate_latest

from agent_doorway.providers.base import ChatRequest, Message, TextDelta
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import BreakerConfig, MemoryBreaker
from agent_doorway.reliability.dispatch import Dispatcher, RetryPolicy
from agent_doorway.telemetry.metrics import Metrics

CHAT = "/v1/chat/completions"
Spans = tuple[Any, InMemorySpanExporter]
ROUTES = {"steady": ["mock-error-503", "mock"]}


def body(model: str, **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}], **extra}


def attempts(exporter: InMemorySpanExporter) -> list[Any]:
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.CLIENT]


def value(client: TestClient, name: str, labels: dict[str, str]) -> float | None:
    found: float | None = client.app.state.metrics.registry.get_sample_value(name, labels)  # type: ignore[attr-defined]
    return found


def routed(**kwargs: Any) -> ProviderRouter:
    return ProviderRouter({"mock": MockProvider()}, routes=ROUTES, **kwargs)


def test_attempt_span_attributes(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    client = make_client(tracer_provider=provider)
    client.post(CHAT, json=body("mock"), headers=auth_headers)
    (span,) = attempts(exporter)
    server = next(s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER)
    assert span.name == "chat mock"
    assert span.parent is not None and span.parent.span_id == server.context.span_id
    a = span.attributes
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.provider.name"] == "mock"
    assert (a["gen_ai.request.model"], a["gen_ai.response.model"]) == ("mock", "mock")
    assert (a["doorway.attempt"], a["doorway.outcome"]) == (1, "ok")
    assert a["gen_ai.usage.input_tokens"] > 0 and a["gen_ai.usage.output_tokens"] > 0
    labels = {"provider": "mock", "model": "mock", "outcome": "ok"}
    assert value(client, "doorway_provider_attempts_total", labels) == 1
    timing = {"provider": "mock", "model": "mock"}
    assert value(client, "doorway_provider_duration_seconds_count", timing) == 1


def test_retries_are_sibling_attempt_spans(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    client = make_client(tracer_provider=provider, router=routed(), retry_max_attempts=3)
    response = client.post(CHAT, json=body("mock-error-503"), headers=auth_headers)
    assert response.status_code >= 500
    spans_ = attempts(exporter)
    assert [s.attributes["doorway.attempt"] for s in spans_] == [1, 2, 3]
    assert {s.attributes["doorway.outcome"] for s in spans_} == {"retryable_error"}
    assert len({s.parent.span_id for s in spans_}) == 1  # siblings under the server span
    assert spans_[0].name == "chat mock-error-503"


def test_fallback_counted_and_spanned(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    client = make_client(tracer_provider=provider, router=routed(), retry_max_attempts=1)
    assert client.post(CHAT, json=body("steady"), headers=auth_headers).status_code == 200
    last = attempts(exporter)[-1]
    assert last.name == "chat steady"
    assert last.attributes["gen_ai.response.model"] == "mock"
    assert value(client, "doorway_fallbacks_total", {"requested_model": "steady"}) == 1


def test_breaker_open_span_and_gauge(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    breaker = MemoryBreaker(BreakerConfig(failure_threshold=1))
    client = make_client(
        tracer_provider=provider, router=routed(), breaker=breaker, retry_max_attempts=1
    )
    client.post(CHAT, json=body("steady"), headers=auth_headers)  # trips mock-error-503
    assert value(client, "doorway_breaker_state", {"target": "mock/mock-error-503"}) == 2
    exporter.clear()
    client.post(CHAT, json=body("steady"), headers=auth_headers)
    outcomes = [s.attributes["doorway.outcome"] for s in attempts(exporter)]
    assert outcomes == ["breaker_open", "ok"]
    skipped = {"provider": "mock", "model": "mock-error-503", "outcome": "breaker_open"}
    assert value(client, "doorway_provider_attempts_total", skipped) == 1
    assert value(client, "doorway_breaker_state", {"target": "mock/mock"}) == 0


def test_unknown_models_are_other(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(router=routed(), retry_max_attempts=1)
    for n in range(5):
        client.post(CHAT, json=body(f"mock-error-50{n}"), headers=auth_headers)
    registry = client.app.state.metrics.registry  # type: ignore[attr-defined]
    exposition = generate_latest(registry).decode()
    assert "mock-error-500" not in exposition and "mock-error-504" not in exposition
    assert 'model="other"' in exposition


@pytest.mark.anyio
async def test_stream_disconnect_ends_spans_once(spans: Spans) -> None:
    provider, exporter = spans
    from agent_doorway.telemetry.setup import tracer

    dispatcher = Dispatcher(
        routed(),
        MemoryBreaker(BreakerConfig()),
        RetryPolicy(max_attempts=1, base_seconds=0, cap_seconds=0),
        tracer=tracer(provider),
        metrics=Metrics(),
    )
    request = ChatRequest(
        model="mock", messages=(Message(role="user", content="hi there"),), max_tokens=50
    )
    events, _ = await dispatcher.stream(request)
    while not isinstance(await anext(events), TextDelta):  # past the StreamStart bookkeeping
        pass
    await events.aclose()  # the client went away
    await events.aclose()
    (span,) = attempts(exporter)
    assert span.attributes["doorway.outcome"] == "incomplete"


def test_dispatch_without_tracer_unchanged(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    assert make_client().post(CHAT, json=body("mock"), headers=auth_headers).status_code == 200


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
