"""Trace export. Spans are batched and sent over OTLP/HTTP; when the collector is down or slow the
batch processor drops them and the exporter logs it. A call never waits for, or fails because of,
tracing."""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from agent_doorway import __version__
from agent_doorway.config import Settings

INSTRUMENTATION = "agent_doorway"


def tracer_provider(settings: Settings) -> TracerProvider | None:
    """A provider exporting to ``settings.otel_endpoint``, or None when it is unset."""
    if not settings.otel_endpoint:
        return None
    resource = Resource.create(
        {"service.name": settings.otel_service_name, "service.version": __version__}
    )
    provider = TracerProvider(resource=resource)
    endpoint = settings.otel_endpoint.rstrip("/") + "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    return provider


def tracer(provider: TracerProvider | None) -> trace.Tracer:
    """The provider's tracer; with no provider, the API's no-op tracer (spans cost nothing)."""
    if provider is None:
        return trace.NoOpTracer()
    return provider.get_tracer(INSTRUMENTATION, __version__)
