"""How upstream failures are sorted: what the agent is told depends on it."""

import httpx2

from agent_doorway.egress.policy import EgressBlocked
from agent_doorway.mcp_proxy.upstream import classify


def test_egress_found_inside_groups_and_causes() -> None:
    wrapped = ExceptionGroup("task group", [RuntimeError("x")])
    try:
        try:
            raise EgressBlocked("svc.example", "egress.metadata")
        except EgressBlocked as inner:
            raise ExceptionGroup("connect", [httpx2.ConnectError("wrapped")]) from inner
    except ExceptionGroup as outer:
        error = classify(ExceptionGroup("all", [wrapped, outer]))
    assert (error.kind, error.rule) == ("egress", "egress.metadata")


def test_timeout_and_other_failures() -> None:
    assert classify(TimeoutError()).kind == "timeout"
    assert classify(ExceptionGroup("g", [TimeoutError()])).kind == "timeout"
    assert classify(RuntimeError("boom")).kind == "failed"
    assert classify(httpx2.ConnectError("refused")).kind == "failed"


def test_httpx_timeouts_are_timeouts() -> None:
    # httpx2's timeouts (read, pool) are not TimeoutError subclasses.
    assert classify(httpx2.ReadTimeout("slow")).kind == "timeout"
    assert classify(httpx2.PoolTimeout("no free connection")).kind == "timeout"
