"""The metrics registry: every documented metric, with its type and labels, and nothing else."""

from prometheus_client import CollectorRegistry

from agent_doorway.telemetry.attributes import bounded, status_class
from agent_doorway.telemetry.metrics import Metrics, start_metrics_server

# (exposed name without _total, type, label names) — the table in the phase 7 plan / ADR 0010.
DOCUMENTED = {
    "doorway_requests": ("counter", {"route", "method", "status_class", "tenant"}),
    "doorway_request_duration_seconds": ("histogram", {"route", "method"}),
    "doorway_provider_attempts": ("counter", {"provider", "model", "outcome"}),
    "doorway_provider_duration_seconds": ("histogram", {"provider", "model"}),
    "doorway_fallbacks": ("counter", {"requested_model"}),
    "doorway_breaker_state": ("gauge", {"target"}),
    "doorway_tokens": ("counter", {"tenant", "team", "model", "direction"}),
    "doorway_cost_micros": ("counter", {"tenant", "team", "model"}),
    "doorway_policy_decisions": ("counter", {"tenant", "action", "rule"}),
    "doorway_tool_calls": ("counter", {"tenant", "server", "action"}),
    "doorway_budget_warnings": ("counter", {"tenant", "team"}),
    "doorway_audit_write_failures": ("counter", {"kind"}),
    "doorway_usage_record_failures": ("counter", set()),
}


def families(metrics: Metrics) -> dict[str, tuple[str, set[str]]]:
    found = {}
    for family in metrics.registry.collect():
        labels: set[str] = set()
        for sample in family.samples:
            labels |= set(sample.labels) - {"le"}
        found[family.name] = (family.type, labels)
    return found


def touch_everything(metrics: Metrics) -> None:
    """Give every labelled metric one child, so its label names show up in the exposition."""
    for name in DOCUMENTED:
        attribute = Metrics.ATTRIBUTES[name]
        instrument = getattr(metrics, attribute)
        labels = DOCUMENTED[name][1]
        child = instrument.labels(**dict.fromkeys(labels, "x")) if labels else instrument
        if DOCUMENTED[name][0] == "histogram":
            child.observe(0.1)
        elif DOCUMENTED[name][0] == "gauge":
            child.set(1)
        else:
            child.inc()


def test_metrics_have_the_documented_names_and_labels() -> None:
    metrics = Metrics()
    touch_everything(metrics)
    found = families(metrics)
    assert set(found) == set(DOCUMENTED)
    for name, (kind, labels) in DOCUMENTED.items():
        assert found[name] == (kind, labels), name


def test_metrics_registries_are_separate() -> None:
    first, second = Metrics(), Metrics()
    first.requests.labels(route="/r", method="POST", status_class="2xx", tenant="a").inc()
    assert second.registry is not first.registry
    value = second.registry.get_sample_value(
        "doorway_requests_total",
        {"route": "/r", "method": "POST", "status_class": "2xx", "tenant": "a"},
    )
    assert value is None


def test_given_registry_is_used() -> None:
    registry = CollectorRegistry()
    assert Metrics(registry).registry is registry


def test_status_class() -> None:
    assert [status_class(c) for c in (200, 204, 302, 404, 429, 500, 503)] == [
        "2xx",
        "2xx",
        "3xx",
        "4xx",
        "4xx",
        "5xx",
        "5xx",
    ]


def test_bounded_maps_unknown_to_other() -> None:
    assert bounded("mock", {"mock", "smart"}) == "mock"
    assert bounded("drop table", {"mock"}) == "other"
    assert bounded(None, {"mock"}) == "other"


def test_metrics_port_zero_starts_nothing() -> None:
    assert start_metrics_server(Metrics(), 0) is None
