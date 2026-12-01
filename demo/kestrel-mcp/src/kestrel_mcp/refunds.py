"""Refund tools: one read, one write. The write is what the gateway keeps from unauthorised teams
and deduplicates when a client retries it with the same idempotency key."""

from dataclasses import asdict, dataclass
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

from kestrel_mcp.orders import find_order

READ_ONLY = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)


@dataclass(frozen=True)
class Refund:
    refund_id: str
    order_id: str
    amount: float
    reason: str


def build_refunds() -> MCPServer:
    server = MCPServer("kestrel-refunds")
    ledger: list[Refund] = []  # one per server instance: a restart forgets everything

    @server.tool(annotations=READ_ONLY)
    def lookup(order_id: str) -> dict[str, Any]:
        """Refunds already issued for an order."""
        order = find_order(order_id)
        return {
            "order_id": order.id,
            "refunds": [asdict(r) for r in ledger if r.order_id == order.id],
        }

    @server.tool(annotations=WRITE)
    def issue(
        order_id: str,
        amount: Annotated[float, Field(gt=0, le=10_000)],
        reason: Annotated[str, Field(min_length=1, max_length=200)],
    ) -> dict[str, Any]:
        """Issue a refund. Every call records a new refund: it is not idempotent by itself."""
        order = find_order(order_id)
        refund = Refund(f"RF-{len(ledger) + 1:05d}", order.id, amount, reason)
        ledger.append(refund)
        return asdict(refund)

    @server.tool(annotations=READ_ONLY)
    def ledger_size() -> dict[str, int]:
        """How many refunds this server has issued (for demos and tests)."""
        return {"size": len(ledger)}

    return server
