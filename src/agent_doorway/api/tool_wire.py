"""Checks shared by both API shapes when they translate tools to and from the canonical model.

Every refusal is a 400 that names the field (``tools[0].function.name``), never the bad value.
"""

import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from agent_doorway.api.errors import GatewayError

# The rule both the OpenAI and the Anthropic APIs apply to tool names.
TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")
EMPTY_OBJECT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}
# Deeper JSON crashes recursive code (schema checks, redaction) with RecursionError; no real tool
# schema or argument object comes close.
MAX_DEPTH = 64


def bad_request(message: str) -> GatewayError:
    return GatewayError(400, "invalid_request", message)


def validate_tool_name(name: str, where: str) -> str:
    if not TOOL_NAME.fullmatch(name):
        raise bad_request(f"{where}: use 1-64 letters, digits, '_' or '-'.")
    return name


def check_depth(value: Any, where: str) -> None:
    """Refuse JSON nested deeper than MAX_DEPTH. Iterative, so it can't overflow the stack."""
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list):
            if depth > MAX_DEPTH:
                raise bad_request(f"{where}: nested too deeply (limit {MAX_DEPTH} levels).")
            children = item.values() if isinstance(item, dict) else item
            stack.extend((child, depth + 1) for child in children)


def _has_key(value: Any, key: str) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item:
                return True
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _remote_refs(value: Any) -> bool:
    """True if any $ref/$dynamicRef anywhere in the schema points outside the schema itself."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("$ref", "$dynamicRef") and not (
                isinstance(item, str) and item.startswith("#")
            ):
                return True
            if _remote_refs(item):
                return True
    elif isinstance(value, list):
        return any(_remote_refs(item) for item in value)
    return False


def check_input_schema(schema: dict[str, Any], where: str) -> None:
    """The tool's argument schema must itself be valid, or no call to it could ever be checked.

    Only local references ("#/$defs/...") are allowed: the schema comes from the client, and a
    reference to a URL would make the gateway fetch it, a server-side request forgery path
    (http://169.254.169.254/... is the cloud metadata service).
    """
    check_depth(schema, where)
    if _remote_refs(schema):
        raise bad_request(f"{where}: only local references ('#/...') are allowed.")
    if _has_key(schema, "unevaluatedProperties") and _has_key(schema, "patternProperties"):
        # jsonschema matches that combination with Python's re, outside the time-boxed checks.
        raise bad_request(
            f"{where}: 'unevaluatedProperties' can't be combined with 'patternProperties'."
        )
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise bad_request(f"{where}: not a valid JSON Schema.") from None


def parse_arguments(raw: str, where: str) -> dict[str, Any]:
    """Tool-call arguments arrive as a JSON string in the OpenAI format; they must be an object."""
    try:
        value = json.loads(raw)
    except ValueError:
        raise bad_request(f"{where}: not valid JSON.") from None
    except RecursionError:
        raise bad_request(f"{where}: nested too deeply (limit {MAX_DEPTH} levels).") from None
    if not isinstance(value, dict):
        raise bad_request(f"{where}: must be a JSON object.")
    check_depth(value, where)
    return value


def compact_json(value: Any) -> str:
    """Arguments as the OpenAI format sends them: one line, no spaces, non-ASCII kept as is."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
