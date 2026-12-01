"""Review fixes for phase 7: no exception text on spans, a loopback metrics listener that can't
stop the gateway, bounded HTTP methods, pre-created failure series, telemetry that can't fail a
call."""

import logging
import socket
from collections.abc import Callable
from typing import Any

from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import generate_latest

from agent_doorway.providers.base import ChatRequest, ChatResponse, ProviderError, Usage
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.telemetry.metrics import Metrics, start_metrics_server

CHAT = "/v1/chat/completions"
MARKER = "zebra-umbrella-7731"
BODY = {"model": "mock", "messages": [{"role": "user", "content": "hello"}]}
Spans = tuple[Any, InMemorySpanExporter]


class EchoingUpstream(MockProvider):
    """An upstream whose error message echoes what it was sent (vLLM, proxies, ...)."""

    async def complete(self, request: ChatRequest) -> ChatResponse:
        raise ProviderError("mock", 500, f"upstream echoed: {MARKER}", True)


class OddUsage(MockProvider):
    async def complete(self, request: ChatRequest) -> ChatResponse:
        response = await super().complete(request)
        return ChatResponse(response.model, response.text, response.stop_reason, Usage(-5, -1))


def test_no_exception_text_on_spans(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    client = make_client(
        tracer_provider=provider,
        router=ProviderRouter({"mock": EchoingUpstream()}),
        retry_max_attempts=1,
    )
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code >= 500
    for span in exporter.get_finished_spans():
        assert MARKER not in repr(dict(span.attributes or {}))
        assert all(MARKER not in repr(dict(e.attributes or {})) for e in span.events)
        assert MARKER not in (span.status.description or "")


def test_metrics_listener_binds_loopback_by_default() -> None:
    from agent_doorway.config import Settings

    assert Settings(_env_file=None).metrics_host == "127.0.0.1"  # type: ignore[call-arg]
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    close = start_metrics_server(Metrics(), port, "127.0.0.1")
    assert close is not None
    close()
    with socket.socket() as again:  # closed for real: the port can be bound again
        again.bind(("127.0.0.1", port))


def test_metrics_port_in_use_is_a_warning_not_a_crash(caplog: Any) -> None:
    caplog.set_level(logging.WARNING)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert start_metrics_server(Metrics(), port, "127.0.0.1") is None
    assert "metrics listener not started" in caplog.text


def test_http_method_label_is_bounded(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], spans: Spans
) -> None:
    provider, exporter = spans
    client = make_client(tracer_provider=provider)
    for n in range(5):
        client.request(f"ZZ{n}", CHAT, headers=auth_headers)
    exposition = generate_latest(client.app.state.metrics.registry).decode()  # type: ignore[attr-defined]
    assert "ZZ" not in exposition
    assert 'method="other"' in exposition
    assert all("ZZ" not in s.name for s in exporter.get_finished_spans())


def test_audit_failure_series_exist_before_the_first_failure() -> None:
    registry = Metrics().registry
    for kind in ("start", "end", "refusal", "body"):
        assert registry.get_sample_value("doorway_audit_write_failures_total", {"kind": kind}) == 0


def test_odd_usage_never_fails_a_call(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(router=ProviderRouter({"mock": OddUsage()}))
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code == 200
