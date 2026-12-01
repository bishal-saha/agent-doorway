import pytest

from agent_doorway.policy.model import Policy, parse_policy
from agent_doorway.policy.tools import (
    check_tool_call,
    declared_tools_allowed,
    tool_policy_name,
)
from agent_doorway.providers.base import ToolCall, ToolDef

SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}, "quantity": {"type": "integer", "minimum": 1}},
    "required": ["order_id"],
    "additionalProperties": False,
}
LOOKUP = ToolDef("orders__lookup", "Find an order", SCHEMA)
DECLARED = {"orders__lookup": LOOKUP}
TEAMS = parse_policy('teams:\n  support:\n    tools: ["orders.*", "ping"]\n', "acme")


def call(name: str = "orders__lookup", **arguments: object) -> ToolCall:
    return ToolCall("call_1", name, dict(arguments) or {"order_id": "KO-1"})


def test_policy_name_mapping() -> None:
    assert tool_policy_name("orders__lookup") == "orders.lookup"
    assert tool_policy_name("orders__refund__issue") == "orders.refund__issue"  # first "__" only
    assert tool_policy_name("ping") == "ping"
    assert tool_policy_name("__x") == ".x"


def test_declared_tools_unrestricted_without_team_list() -> None:
    tools = [LOOKUP, ToolDef("anything", None, SCHEMA)]
    assert declared_tools_allowed(Policy(), "acme", "support", tools).allowed
    assert declared_tools_allowed(TEAMS, "acme", "research", tools).allowed


def test_declared_tool_not_in_team_list_refused() -> None:
    tools = [LOOKUP, ToolDef("refunds__issue", None, SCHEMA)]
    decision = declared_tools_allowed(TEAMS, "acme", "support", tools)
    assert not decision.allowed
    assert decision.rule == "teams.support.tools"
    assert decision.message == "Tool 'refunds__issue' is not allowed for team acme/support."
    assert declared_tools_allowed(
        TEAMS, "acme", "support", [LOOKUP, ToolDef("ping", None, SCHEMA)]
    ).allowed


def test_call_to_undeclared_tool_refused() -> None:
    decision = check_tool_call(call("refunds__issue"), DECLARED, Policy(), "acme", "support")
    assert not decision.allowed
    assert decision.rule == "output.tool_not_declared"


def test_call_with_bad_arguments_refused_message_has_no_value() -> None:
    cases = [
        ({"quantity": 2}, "(root)", "required"),
        ({"order_id": 1234567}, "properties/order_id", "type"),
        ({"order_id": "KO-1", "quantity": 0}, "properties/quantity", "minimum"),
        ({"order_id": "KO-1", "jane@example.com": "x"}, "(root)", "additionalProperties"),
    ]
    for arguments, path, keyword in cases:
        decision = check_tool_call(
            ToolCall("call_1", "orders__lookup", arguments), DECLARED, Policy(), "acme", "support"
        )
        assert not decision.allowed
        assert decision.rule == "output.tool_arguments"
        # The place comes from the schema, never from the arguments: a key can be data too.
        prefix = "The model's call to tool 'orders__lookup' has invalid arguments"
        assert decision.message == f"{prefix}: schema {path} fails '{keyword}'."
        for value in ("1234567", "jane@example.com"):
            assert value not in decision.message


def test_call_allowed() -> None:
    assert check_tool_call(call(), DECLARED, Policy(), "acme", "support").allowed
    assert check_tool_call(call(), DECLARED, TEAMS, "acme", "support").allowed


def test_call_to_declared_but_disallowed_tool_refused() -> None:
    declared = {**DECLARED, "refunds__issue": ToolDef("refunds__issue", None, {"type": "object"})}
    refund = ToolCall("call_2", "refunds__issue", {})
    decision = check_tool_call(refund, declared, TEAMS, "acme", "support")
    assert not decision.allowed
    assert decision.rule == "teams.support.tools"


def test_remote_ref_in_schema_is_never_fetched_and_blocks(
    monkeypatch: "pytest.MonkeyPatch",
) -> None:
    # Ingestion refuses such schemas; this pins the second line of defence (fail closed).
    import urllib.request

    fetched: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda url, *a, **k: fetched.append(str(url)))
    schema = {"type": "object", "properties": {"x": {"$ref": "http://169.254.169.254/latest"}}}
    declared = {"orders__lookup": ToolDef("orders__lookup", None, schema)}
    call = ToolCall("call_1", "orders__lookup", {"x": 1})
    decision = check_tool_call(call, declared, Policy(), "acme", "support")
    assert not decision.allowed
    assert decision.rule == "output.tool_schema"
    assert fetched == []


def test_catastrophic_pattern_is_cut_off_and_blocks() -> None:
    import time

    def check(pattern: str, value: str) -> tuple[object, float]:
        schema = {"type": "object", "properties": {"q": {"type": "string", "pattern": pattern}}}
        declared = {"search": ToolDef("search", None, schema)}
        started = time.perf_counter()
        decision = check_tool_call(
            ToolCall("c", "search", {"q": value}), declared, Policy(), "acme", "support"
        )
        assert not decision.allowed
        return decision.rule, time.perf_counter() - started

    # Python's re needs hours for these; the gateway answers within its time budget.
    rule, seconds = check("^(a+)+$", "a" * 40 + "!")  # regex spots this one: a quick "no match"
    assert (rule, seconds < 1.0) == ("output.tool_arguments", True)
    rule, seconds = check("^(a|aa)+$", "a" * 60 + "!")  # this one runs out of time: fail closed
    assert (rule, seconds < 1.0) == ("output.tool_schema", True)


def test_patterns_still_work() -> None:
    schema = {
        "type": "object",
        "properties": {"order_id": {"type": "string", "pattern": "^KO-[0-9]+$"}},
        "patternProperties": {"^x-": {"type": "integer"}},
    }
    declared = {"lookup": ToolDef("lookup", None, schema)}
    ok = ToolCall("call_1", "lookup", {"order_id": "KO-12", "x-n": 1})
    bad = ToolCall("call_1", "lookup", {"order_id": "12"})
    bad_key = ToolCall("call_1", "lookup", {"order_id": "KO-1", "x-n": "no"})
    assert check_tool_call(ok, declared, Policy(), "acme", "support").allowed
    assert (
        check_tool_call(bad, declared, Policy(), "acme", "support").rule == "output.tool_arguments"
    )
    assert (
        check_tool_call(bad_key, declared, Policy(), "acme", "support").rule
        == "output.tool_arguments"
    )


def test_self_referencing_schema_fails_closed() -> None:
    schema = {"type": "object", "properties": {"x": {"$ref": "#/properties/x"}}}
    declared = {"loop": ToolDef("loop", None, schema)}
    decision = check_tool_call(
        ToolCall("call_1", "loop", {"x": 1}), declared, Policy(), "acme", "support"
    )
    assert not decision.allowed
    assert decision.rule == "output.tool_schema"


def test_deeply_nested_model_arguments_fail_closed() -> None:
    value: object = 1
    for _ in range(5000):
        value = {"a": value}
    schema = {"type": "object", "properties": {"a": {"$ref": "#"}}}
    declared = {"deep": ToolDef("deep", None, schema)}
    decision = check_tool_call(
        ToolCall("c", "deep", {"a": value}), declared, Policy(), "acme", "support"
    )
    assert not decision.allowed
