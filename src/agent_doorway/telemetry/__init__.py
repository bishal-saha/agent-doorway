"""Observability: traces (OpenTelemetry, exported over OTLP) and metrics (Prometheus), ADR 0010.

Nothing here may carry text: span attributes and metric labels hold names, ids, counts and
outcomes only, never prompts, responses, tool arguments or results, or keys.
"""

from dataclasses import dataclass, field

from opentelemetry import trace

from agent_doorway.telemetry.metrics import Metrics


@dataclass(frozen=True)
class Telemetry:
    """What code outside a request (the MCP proxy) needs to make spans and count."""

    tracer: trace.Tracer = field(default_factory=trace.NoOpTracer)
    metrics: Metrics = field(default_factory=Metrics)
