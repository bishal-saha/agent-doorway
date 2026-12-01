"""Shared tool checks: client-supplied JSON Schemas must never make the gateway fetch a URL."""

import urllib.request
from typing import Any

import pytest

from agent_doorway.api.errors import GatewayError
from agent_doorway.api.tool_wire import check_input_schema

REMOTE = [
    {"$ref": "http://169.254.169.254/latest/meta-data"},
    {"type": "object", "properties": {"x": {"$ref": "https://example.com/schema.json"}}},
    {"$defs": {"a": {"$ref": "other.json#/a"}}, "type": "object"},
    {"items": [{"$dynamicRef": "file:///etc/passwd"}]},
]


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    fetched: list[str] = []

    def refuse(url: Any, *args: Any, **kwargs: Any) -> Any:
        fetched.append(str(url))
        raise AssertionError("the gateway tried to fetch a schema")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    return fetched


@pytest.mark.parametrize("schema", REMOTE)
def test_remote_ref_refused(schema: dict[str, Any]) -> None:
    with pytest.raises(GatewayError) as info:
        check_input_schema(schema, "tools[0].input_schema")
    assert info.value.status == 400
    assert info.value.message == (
        "tools[0].input_schema: only local references ('#/...') are allowed."
    )
    assert "169.254" not in info.value.message


def test_local_ref_allowed() -> None:
    schema = {
        "$defs": {"id": {"type": "string"}},
        "type": "object",
        "properties": {"order_id": {"$ref": "#/$defs/id"}},
    }
    check_input_schema(schema, "tools[0].input_schema")


def nested(depth: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(depth):
        schema = {"type": "object", "properties": {"x": schema}}
    return schema


def test_deeply_nested_schema_refused_not_500() -> None:
    with pytest.raises(GatewayError) as info:
        check_input_schema(nested(200), "tools[0].input_schema")
    assert info.value.message == "tools[0].input_schema: nested too deeply (limit 64 levels)."
    check_input_schema(nested(20), "tools[0].input_schema")


def test_deeply_nested_arguments_refused_not_500() -> None:
    from agent_doorway.api.tool_wire import check_depth, parse_arguments

    deep = '{"a":' * 3000 + "1" + "}" * 3000
    with pytest.raises(GatewayError) as info:
        parse_arguments(deep, "messages[1].tool_calls[0].function.arguments")
    assert info.value.message.endswith("nested too deeply (limit 64 levels).")
    value: Any = 1
    for _ in range(100):
        value = {"a": value}
    with pytest.raises(GatewayError):
        check_depth(value, "messages[1].content[0].input")


def test_unevaluated_with_pattern_properties_refused() -> None:
    # jsonschema evaluates that combination with Python's re, outside the time-boxed checks.
    schema = {"type": "object", "patternProperties": {"^x-": {}}, "unevaluatedProperties": False}
    with pytest.raises(GatewayError) as info:
        check_input_schema(schema, "tools[0].input_schema")
    assert info.value.message == (
        "tools[0].input_schema: 'unevaluatedProperties' can't be combined with 'patternProperties'."
    )
