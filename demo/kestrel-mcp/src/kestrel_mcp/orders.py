"""Read-only order tools."""

from functools import cache
from typing import Any

from kestrel.data import generate
from kestrel.data.model import Order
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

READ_ONLY = ToolAnnotations(read_only_hint=True)


@cache
def _orders() -> dict[str, Order]:
    # A small, seeded slice of the data set: the same orders on every start.
    return {order.id: order for order in generate(seed=2026, scale=0.05).orders}


def demo_order_ids() -> list[str]:
    return sorted(_orders())


def find_order(order_id: str) -> Order:
    order = _orders().get(order_id.strip().upper())
    if order is None:
        raise ToolError(f"No order {order_id}. Order ids look like {demo_order_ids()[0]}.")
    return order


def build_orders() -> MCPServer:
    server = MCPServer("kestrel-orders")

    @server.tool(annotations=READ_ONLY)
    def lookup(order_id: str) -> dict[str, Any]:
        """An order's status, date, total and items."""
        order = find_order(order_id)
        return {
            "id": order.id,
            "status": str(order.status),
            "placed_at": order.placed_at.date().isoformat(),
            "currency": order.currency,
            "total": order.total_cents / 100,
            "items": sum(line.quantity for line in order.lines),
        }

    @server.tool(annotations=READ_ONLY)
    def status(order_id: str) -> dict[str, str]:
        """Just an order's status."""
        order = find_order(order_id)
        return {"id": order.id, "status": str(order.status)}

    return server
