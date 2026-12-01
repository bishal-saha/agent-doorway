"""The demo upstream servers, called in-process (no HTTP)."""

import json
from typing import Any

import pytest
from kestrel_mcp.orders import build_orders, demo_order_ids
from kestrel_mcp.refunds import build_refunds
from mcp import Client

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def payload(result: Any) -> Any:
    return json.loads(result.content[0].text)


async def test_orders_lookup_and_status() -> None:
    order_id = demo_order_ids()[0]
    async with Client(build_orders()) as client:
        lookup = payload(await client.call_tool("lookup", {"order_id": order_id}))
        status = payload(await client.call_tool("status", {"order_id": order_id}))
    assert lookup["id"] == order_id
    assert set(lookup) >= {"status", "placed_at", "currency", "total", "items"}
    assert status == {"id": order_id, "status": lookup["status"]}


async def test_unknown_order_is_tool_error() -> None:
    async with Client(build_orders()) as client:
        result = await client.call_tool("lookup", {"order_id": "KO-NOPE"})
    assert result.is_error
    assert "No order KO-NOPE" in result.content[0].text


async def test_refund_issue_records_and_counts() -> None:
    order_id = demo_order_ids()[0]
    async with Client(build_refunds()) as client:
        before = payload(await client.call_tool("ledger_size", {}))
        issued = payload(
            await client.call_tool(
                "issue", {"order_id": order_id, "amount": 12.5, "reason": "damaged on arrival"}
            )
        )
        after = payload(await client.call_tool("ledger_size", {}))
        refunds = payload(await client.call_tool("lookup", {"order_id": order_id}))
    assert issued["refund_id"] == f"RF-{before['size'] + 1:05d}"
    assert after["size"] == before["size"] + 1
    assert refunds["refunds"][-1]["amount"] == 12.5


async def test_refund_amount_must_be_positive() -> None:
    async with Client(build_refunds()) as client:
        result = await client.call_tool(
            "issue", {"order_id": demo_order_ids()[0], "amount": 0, "reason": "x"}
        )
    assert result.is_error


async def test_annotations_mark_read_and_write() -> None:
    async with Client(build_orders()) as orders, Client(build_refunds()) as refunds:
        order_tools = {t.name: t for t in (await orders.list_tools()).tools}
        refund_tools = {t.name: t for t in (await refunds.list_tools()).tools}
    assert set(order_tools) == {"lookup", "status"}
    assert all(t.annotations and t.annotations.read_only_hint for t in order_tools.values())
    assert set(refund_tools) == {"lookup", "issue", "ledger_size"}
    issue = refund_tools["issue"].annotations
    assert issue is not None
    assert (issue.read_only_hint, issue.destructive_hint, issue.idempotent_hint) == (
        False,
        True,
        False,
    )
    assert refund_tools["lookup"].annotations.read_only_hint  # type: ignore[union-attr]
