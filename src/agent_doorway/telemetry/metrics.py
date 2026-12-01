"""Every Prometheus metric the gateway exposes, in one registry per app (tests get a fresh one).

The table in ADR 0010 is the contract: names, types and labels. A test checks the dashboards use
only these metrics and use all of them (no metric no panel shows, no panel with no metric).
"""

import logging
from collections.abc import Callable
from typing import ClassVar

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

Closer = Callable[[], None]
log = logging.getLogger(__name__)


class Metrics:
    # exposed family name -> attribute (used by the tests and the dashboard check)
    ATTRIBUTES: ClassVar[dict[str, str]] = {
        "doorway_requests": "requests",
        "doorway_request_duration_seconds": "request_duration",
        "doorway_provider_attempts": "provider_attempts",
        "doorway_provider_duration_seconds": "provider_duration",
        "doorway_fallbacks": "fallbacks",
        "doorway_breaker_state": "breaker_state",
        "doorway_tokens": "tokens",
        "doorway_cost_micros": "cost_micros",
        "doorway_policy_decisions": "policy_decisions",
        "doorway_tool_calls": "tool_calls",
        "doorway_budget_warnings": "budget_warnings",
        "doorway_audit_write_failures": "audit_write_failures",
        "doorway_usage_record_failures": "usage_record_failures",
    }

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry if registry is not None else CollectorRegistry()
        r = self.registry
        self.requests = Counter(
            "doorway_requests",
            "HTTP requests, by route template and status class.",
            ["route", "method", "status_class", "tenant"],
            registry=r,
        )
        self.request_duration = Histogram(
            "doorway_request_duration_seconds",
            "Time from request to the end of the response body.",
            ["route", "method"],
            registry=r,
        )
        self.provider_attempts = Counter(
            "doorway_provider_attempts",
            "Calls to a provider target, by outcome (ok, retryable_error, error, breaker_open).",
            ["provider", "model", "outcome"],
            registry=r,
        )
        self.provider_duration = Histogram(
            "doorway_provider_duration_seconds",
            "Time one provider attempt took.",
            ["provider", "model"],
            registry=r,
        )
        self.fallbacks = Counter(
            "doorway_fallbacks",
            "Calls answered by a target other than the first in the model's chain.",
            ["requested_model"],
            registry=r,
        )
        self.breaker_state = Gauge(
            "doorway_breaker_state",
            "Breaker per target, as this process last saw it: 0 closed, 1 half-open, 2 open.",
            ["target"],
            registry=r,
        )
        self.tokens = Counter(
            "doorway_tokens",
            "Tokens used, by served model and direction (input, output).",
            ["tenant", "team", "model", "direction"],
            registry=r,
        )
        self.cost_micros = Counter(
            "doorway_cost_micros",
            "Cost in micro-dollars (USD / 1,000,000) of priced calls.",
            ["tenant", "team", "model"],
            registry=r,
        )
        self.policy_decisions = Counter(
            "doorway_policy_decisions",
            "Requests blocked or flagged, by rule id.",
            ["tenant", "action", "rule"],
            registry=r,
        )
        self.tool_calls = Counter(
            "doorway_tool_calls",
            "MCP tool calls through the gateway, by outcome (allow, block, error).",
            ["tenant", "server", "action"],
            registry=r,
        )
        self.budget_warnings = Counter(
            "doorway_budget_warnings",
            "Responses that carried a budget warning header.",
            ["tenant", "team"],
            registry=r,
        )
        self.audit_write_failures = Counter(
            "doorway_audit_write_failures",
            "Audit rows or captured bodies that could not be written (start, end, refusal, body).",
            ["kind"],
            registry=r,
        )
        # Pre-created at 0: a series that first appears at 1 makes increase() miss that failure.
        for kind in ("start", "end", "refusal", "body"):
            self.audit_write_failures.labels(kind=kind)
        self.usage_record_failures = Counter(
            "doorway_usage_record_failures",
            "Usage records that could not be written (the call went ahead).",
            registry=r,
        )


def start_metrics_server(metrics: Metrics, port: int, host: str = "127.0.0.1") -> Closer | None:
    """Serve ``/metrics`` on its own port in a background thread; None when the port is 0, or
    when it can't be opened (a warning: metrics must never stop the gateway from starting)."""
    if port == 0:
        return None
    try:
        server, thread = start_http_server(port, addr=host, registry=metrics.registry)
    except OSError as error:
        log.warning("metrics listener not started on %s:%s (%s)", host, port, error.strerror)
        return None

    def close() -> None:
        server.shutdown()
        server.server_close()  # release the socket, not just stop serving
        thread.join(timeout=5)

    return close
