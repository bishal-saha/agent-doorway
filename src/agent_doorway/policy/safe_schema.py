"""Validate a model's tool arguments against a client-supplied JSON Schema, safely.

The schema comes from the client, so three things it could do to the gateway are shut off:

- **fetch a URL** through a remote ``$ref``: refused at ingestion (``api/tool_wire.py``), and the
  validator's registry never retrieves anything;
- **freeze the event loop** with a catastrophic regular expression in ``pattern`` or
  ``patternProperties`` (``^(a+)+$`` on 40 characters runs for hours): those keywords, and
  ``additionalProperties`` which also matches ``patternProperties``, use the ``regex`` library
  with a timeout, all under one time budget per call. (``unevaluatedProperties`` would match them
  with Python's ``re``, so ingestion refuses it next to ``patternProperties``.)
- **crash the request** with a self-referencing or very deeply nested schema or arguments:
  ``RecursionError`` is caught.

Any of these makes the call unverifiable, and an unverifiable call is blocked (fail closed).
"""

import time
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from typing import Any

import regex
from jsonschema import Draft202012Validator, ValidationError, validators
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource, Unresolvable

BUDGET_SECONDS = 0.2  # all pattern matching for one tool call, together
_deadline: ContextVar[float] = ContextVar("pattern_deadline", default=0.0)


class SchemaProblem(Exception):
    """The schema could not be applied safely; the call can't be verified."""


def _never_retrieve(uri: str) -> Resource:
    raise NoSuchResource(ref=uri)  # type: ignore[call-arg]  # attrs class; stubs miss the field


NO_RETRIEVAL: Registry = Registry(retrieve=_never_retrieve)  # type: ignore[call-arg]  # attrs


def _search(pattern: str, text: str) -> bool:
    remaining = _deadline.get() - time.monotonic()
    if remaining <= 0:
        raise SchemaProblem("pattern matching ran out of time")
    try:
        return regex.search(pattern, text, timeout=remaining) is not None
    except TimeoutError:
        raise SchemaProblem("pattern matching ran out of time") from None
    except regex.error:
        raise SchemaProblem("invalid pattern") from None


def _pattern(
    validator: Any, pattern: str, instance: Any, schema: Mapping[str, Any]
) -> Iterator[ValidationError]:
    if validator.is_type(instance, "string") and not _search(pattern, instance):
        yield ValidationError("does not match the pattern")  # never echo the value


def _pattern_properties(
    validator: Any, patterns: Mapping[str, Any], instance: Any, schema: Mapping[str, Any]
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    for pattern, subschema in patterns.items():
        for key, value in instance.items():
            if _search(pattern, key):
                yield from validator.descend(value, subschema, path=key, schema_path=pattern)


def _additional_properties(
    validator: Any, additional: Any, instance: Any, schema: Mapping[str, Any]
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    declared = schema.get("properties", {})
    patterns = schema.get("patternProperties", {})
    extras = [
        key
        for key in instance
        if key not in declared and not any(_search(p, key) for p in patterns)
    ]
    if validator.is_type(additional, "object"):
        for key in extras:
            yield from validator.descend(instance[key], additional, path=key)
    elif additional is False and extras:
        yield ValidationError("additional properties are not allowed")  # never echo the keys


# The stubs leave validators.extend untyped; the result is a Draft 2020-12 validator class.
SafeValidator: Any = validators.extend(  # type: ignore[no-untyped-call]
    Draft202012Validator,
    {
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
        "additionalProperties": _additional_properties,
    },
)


def first_error(schema: Mapping[str, Any], arguments: Any) -> ValidationError | None:
    """The first way the arguments break the schema, or None. Raises SchemaProblem if the schema
    can't be applied safely (unresolvable reference, recursion, regex out of time)."""
    token = _deadline.set(time.monotonic() + BUDGET_SECONDS)
    try:
        validator = SafeValidator(schema, registry=NO_RETRIEVAL)
        return next(iter(validator.iter_errors(arguments)), None)
    except (Unresolvable, RecursionError) as exc:
        raise SchemaProblem(type(exc).__name__) from None
    finally:
        _deadline.reset(token)
