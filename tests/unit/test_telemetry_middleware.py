"""Server spans, W3C trace context, the trace id header, and the request metrics."""

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

CHAT = "/v1/chat/completions"
BODY = {"model": "mock", "messages": [{"role": "user", "content": "hello"}]}
TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT = "00f067aa0ba902b7"

Spans = tuple[Any, InMemorySpanExporter]


def server_spans(exporter: InMemorySpanExporter) -> list[Any]:
    return [s for s in exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


def sample(client: TestClient, name: str, labels: dict[str, str]) -> float | None:
    value: float | None = client.app.state.metrics.registry.get_sample_value(name, labels)  # type: ignore[attr-defined]
    return value


def test_server_span_per_request(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    make_client(tracer_provider=provider).post(CHAT, json=BODY, headers=auth_headers)
    (span,) = server_spans(exporter)
    assert span.name == "POST /v1/chat/completions"
    assert span.attributes["http.request.method"] == "POST"
    assert span.attributes["http.route"] == "/v1/chat/completions"
    assert span.attributes["http.response.status_code"] == 200
    assert span.attributes["doorway.tenant"] == "acme"
    assert span.attributes["doorway.team"] == "support"


def test_trace_id_header_matches_span(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    response = make_client(tracer_provider=provider).post(CHAT, json=BODY, headers=auth_headers)
    (span,) = server_spans(exporter)
    assert response.headers["x-doorway-trace-id"] == f"{span.context.trace_id:032x}"


def test_no_tracing_no_trace_header(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    response = make_client().post(CHAT, json=BODY, headers=auth_headers)
    assert response.status_code == 200
    assert "x-doorway-trace-id" not in response.headers


def test_traceparent_is_continued(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    headers = {**auth_headers, "traceparent": f"00-{TRACE}-{PARENT}-01"}
    response = make_client(tracer_provider=provider).post(CHAT, json=BODY, headers=headers)
    (span,) = server_spans(exporter)
    assert f"{span.context.trace_id:032x}" == TRACE == response.headers["x-doorway-trace-id"]
    assert span.parent is not None and f"{span.parent.span_id:016x}" == PARENT


@pytest.mark.parametrize(
    "traceparent",
    [f"ff-{TRACE}-{PARENT}-01", f"00-{'0' * 32}-{PARENT}-01", "00-" + "a" * 1024],
)
def test_bad_traceparent_starts_new_trace(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    spans: Spans,
    traceparent: str,
) -> None:
    provider, exporter = spans
    headers = {**auth_headers, "traceparent": traceparent}
    response = make_client(tracer_provider=provider).post(CHAT, json=BODY, headers=headers)
    assert response.status_code == 200
    (span,) = server_spans(exporter)
    assert span.parent is None
    assert f"{span.context.trace_id:032x}" not in (TRACE, "0" * 32)


def test_mcp_route_is_a_template(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    make_client(tracer_provider=provider).post("/v1/mcp/orders", json={}, headers=auth_headers)
    (span,) = server_spans(exporter)
    assert span.attributes["http.route"] == "/v1/mcp/{server}"
    assert span.name == "POST /v1/mcp/{server}"


def test_request_metrics(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client()
    client.post(CHAT, json=BODY, headers=auth_headers)
    labels = {"route": CHAT, "method": "POST", "status_class": "2xx", "tenant": "acme"}
    assert sample(client, "doorway_requests_total", labels) == 1
    duration = {"route": CHAT, "method": "POST"}
    assert sample(client, "doorway_request_duration_seconds_count", duration) == 1


def test_401_counted_without_tenant(make_client: Callable[..., TestClient]) -> None:
    client = make_client()
    client.post(CHAT, json=BODY, headers={"Authorization": "Bearer nope"})
    labels = {"route": CHAT, "method": "POST", "status_class": "4xx", "tenant": "none"}
    assert sample(client, "doorway_requests_total", labels) == 1


def test_unmatched_path_is_one_label(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client()
    for n in range(5):
        client.get(f"/no/such/{n}", headers=auth_headers)
    labels = {"route": "unmatched", "method": "GET", "status_class": "4xx", "tenant": "none"}
    assert sample(client, "doorway_requests_total", labels) == 5


def test_health_not_traced(make_client: Callable[..., TestClient], spans: Spans) -> None:
    provider, exporter = spans
    client = make_client(tracer_provider=provider)
    client.get("/healthz")
    assert server_spans(exporter) == []
    labels = {"route": "/healthz", "method": "GET", "status_class": "2xx", "tenant": "none"}
    assert sample(client, "doorway_requests_total", labels) is None


def test_streaming_response_passes_through(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    body = {**BODY, "stream": True}
    traced = make_client(tracer_provider=provider).post(CHAT, json=body, headers=auth_headers)
    assert traced.status_code == 200
    assert traced.text.endswith("data: [DONE]\n\n")
    assert len(server_spans(exporter)) == 1


def test_unbounded_inputs_never_become_labels(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    from prometheus_client import generate_latest

    client = make_client()
    for n in range(50):
        client.post(CHAT, json={**BODY, "model": f"made-up-{n}"}, headers=auth_headers)
        client.post(f"/v1/mcp/server-{n}", json={}, headers=auth_headers)
    exposition = generate_latest(client.app.state.metrics.registry).decode()  # type: ignore[attr-defined]
    assert "made-up-" not in exposition
    assert "server-" not in exposition
