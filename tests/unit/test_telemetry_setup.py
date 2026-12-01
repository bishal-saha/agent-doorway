"""Trace export: only when an endpoint is set, and never able to fail a call."""

import time

from opentelemetry.sdk.trace import TracerProvider

from agent_doorway.config import Settings
from agent_doorway.telemetry.setup import tracer, tracer_provider


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_no_endpoint_no_provider() -> None:
    assert tracer_provider(settings()) is None
    with tracer(None).start_as_current_span("noop") as span:
        assert not span.get_span_context().is_valid  # the API's no-op tracer


def test_empty_endpoint_means_unset() -> None:
    assert tracer_provider(settings(otel_endpoint="")) is None


def test_endpoint_builds_batch_exporter() -> None:
    provider = tracer_provider(settings(otel_endpoint="http://tempo:4318"))
    assert isinstance(provider, TracerProvider)
    assert provider.resource.attributes["service.name"] == "agent-doorway"
    provider.shutdown()


def test_service_name_setting() -> None:
    provider = tracer_provider(settings(otel_endpoint="http://t:4318", otel_service_name="gw-2"))
    assert provider is not None
    assert provider.resource.attributes["service.name"] == "gw-2"
    provider.shutdown()


def test_exporter_down_never_fails_a_call() -> None:
    provider = tracer_provider(settings(otel_endpoint="http://127.0.0.1:9"))
    assert provider is not None
    with tracer(provider).start_as_current_span("call") as span:
        assert span.get_span_context().is_valid
    started = time.monotonic()
    provider.shutdown()  # flushes to a closed port: logged, not raised
    assert time.monotonic() - started < 15
