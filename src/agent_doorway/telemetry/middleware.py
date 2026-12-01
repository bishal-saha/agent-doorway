"""The server span and the request metrics, as a plain ASGI middleware.

Plain ASGI (not Starlette's ``BaseHTTPMiddleware``) so streaming bodies pass through untouched.
For each HTTP request (health probes excluded) it:

- continues the caller's W3C trace (``traceparent``); a malformed header starts a new trace;
- opens a SERVER span, named ``{method} {route template}`` once routing has matched (never the raw
  path: ``/v1/mcp/{server}``, not ``/v1/mcp/orders``), ``unmatched`` when nothing did;
- adds ``X-Doorway-Trace-Id`` to the response when tracing is on;
- counts the request and its duration when the response body ends or the connection closes.

The tenant label is the authenticated tenant's slug (a database row), ``none`` before auth.
"""

import time
from collections.abc import Callable, Iterable
from typing import Any

from opentelemetry import context, trace
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_doorway.telemetry.attributes import bounded, status_class
from agent_doorway.telemetry.metrics import Metrics

SKIPPED = frozenset({"/healthz", "/readyz"})
METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
PROPAGATOR = TraceContextTextMapPropagator()


def route_template(scope: Scope, routes: Iterable[BaseRoute]) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    if isinstance(path, str):
        return path
    for candidate in routes:  # routes Starlette matched without recording them in the scope
        match, _ = candidate.matches(scope)
        if match == Match.FULL and isinstance(getattr(candidate, "path", None), str):
            return str(candidate.path)  # type: ignore[attr-defined]
    return "unmatched"


class TelemetryMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        tracer: trace.Tracer,
        metrics: Metrics,
        routes: Callable[[], Iterable[BaseRoute]],
    ) -> None:
        self.app = app
        self.tracer = tracer
        self.metrics = metrics
        self.routes = routes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in SKIPPED:
            await self.app(scope, receive, send)
            return
        carrier = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        method = bounded(scope["method"], METHODS)  # a label and span name: never client text
        span = self.tracer.start_span(
            f"{method} unmatched", context=PROPAGATOR.extract(carrier), kind=SpanKind.SERVER
        )
        span.set_attribute("http.request.method", method)
        token = context.attach(trace.set_span_in_context(span))
        started = time.monotonic()
        status = 500
        finished = False

        def finish() -> None:
            nonlocal finished
            if finished:
                return
            finished = True
            route = route_template(scope, self.routes())
            span.update_name(f"{method} {route}")
            span.set_attribute("http.route", route)
            span.set_attribute("http.response.status_code", status)
            if status >= 500:
                span.set_status(Status(StatusCode.ERROR))
            principal: Any = scope.get("state", {}).get("principal")
            tenant = principal.tenant_slug if principal is not None else "none"
            self.metrics.requests.labels(
                route=route, method=method, status_class=status_class(status), tenant=tenant
            ).inc()
            self.metrics.request_duration.labels(route=route, method=method).observe(
                time.monotonic() - started
            )
            span.end()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                span_context = span.get_span_context()
                if span_context.is_valid:
                    header = (b"x-doorway-trace-id", f"{span_context.trace_id:032x}".encode())
                    message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                finish()

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            finish()  # the connection closed, or the app raised: still one span, one count
            context.detach(token)
