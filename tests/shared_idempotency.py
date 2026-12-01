"""Behaviour every IdempotencyStore must have (memory in unit tests, Redis in integration)."""

from collections.abc import Awaitable, Callable

from mcp_types import CallToolResult, TextContent

from agent_doorway.mcp_proxy.idempotency import IdempotencyStore

Make = Callable[[], Awaitable[IdempotencyStore]]
RESULT = CallToolResult(content=[TextContent(type="text", text='{"refund": 1}')])


async def first_call_is_new_then_pending(make: Make) -> None:
    store = await make()
    assert await store.begin("k1") == "new"
    assert await store.begin("k1") == "pending"


async def finished_result_is_replayed(make: Make) -> None:
    store = await make()
    assert await store.begin("k2") == "new"
    await store.finish("k2", RESULT)
    assert await store.begin("k2") == RESULT


async def abandoned_key_can_run_again(make: Make) -> None:
    store = await make()
    assert await store.begin("k3") == "new"
    await store.abandon("k3")
    assert await store.begin("k3") == "new"


async def keys_are_independent(make: Make) -> None:
    store = await make()
    assert await store.begin("a") == "new"
    assert await store.begin("b") == "new"


async def unknown_outcome_is_reported(make: Make) -> None:
    store = await make()
    assert await store.begin("k4") == "new"
    await store.mark_unknown("k4")
    assert await store.begin("k4") == "unknown"


ALL = [
    unknown_outcome_is_reported,
    first_call_is_new_then_pending,
    finished_result_is_replayed,
    abandoned_key_can_run_again,
    keys_are_independent,
]
