"""A small Kestrel Outfitters support agent that reaches everything through Agent Doorway.

The model (the mock provider, so no API key) is called with the OpenAI SDK at /v1; the tools are
reached with the MCP SDK at /v1/mcp/<server>. The agent never talks to a provider or to an MCP
server directly. Run it with `make demo-agent` (it creates the keys and picks a demo order).

What it shows:
1. a normal agent turn: the model asks for a tool, the agent runs it through the gateway, the
   model answers from the result;
2. the support team can't even see refunds.issue, and calling it by name is refused;
3. the finance team issues a refund, the client retries with the same idempotency key, and the
   refund ledger grows by one, not two.
"""

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import openai
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from trace_context import Ticket

GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:8080")
SUPPORT_KEY = os.environ["DOORWAY_SUPPORT_KEY"]
FINANCE_KEY = os.environ["DOORWAY_FINANCE_KEY"]
ORDER = os.environ["KESTREL_ORDER"]
# `make live-run`: a real Claude model and a task id; otherwise the mock, as in every demo.
LIVE_MODEL = os.environ.get("LIVE_MODEL")
LIVE_TASK = os.environ.get("LIVE_TASK")
# The live tenant has only the orders server (policies/live.yaml): opening another would be a 404.
LIVE_SERVERS = ("orders",)


@asynccontextmanager
async def mcp(server: str, key: str, ticket: Ticket | None = None) -> AsyncIterator[Client]:
    trace = ticket.headers() if ticket is not None else {}
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}", **trace})
    async with (
        http,
        Client(streamable_http_client(f"{GATEWAY}/v1/mcp/{server}", http_client=http)) as c,
    ):
        yield c


def text(result: Any) -> str:
    return str(result.content[0].text)


def short(value: str, limit: int = 80) -> str:
    """One line for printing: JSON results come back pretty-printed."""
    return " ".join(value.split())[:limit]


async def function_tools(
    key: str, servers: list[str], ticket: Ticket | None = None
) -> list[dict[str, Any]]:
    """MCP tools as model functions: server "orders", tool "lookup" -> "orders__lookup"."""
    tools = []
    for server in servers:
        async with mcp(server, key, ticket) as client:
            for tool in (await client.list_tools()).tools:
                tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": f"{server}__{tool.name}",
                            "description": tool.description or "",
                            "parameters": tool.input_schema,
                        },
                    }
                )
    return tools


async def run_tool_call(key: str, call: Any, ticket: Ticket | None = None) -> str:
    server, tool = call.function.name.split("__", 1)
    async with mcp(server, key, ticket) as client:
        result = await client.call_tool(tool, json.loads(call.function.arguments))
    return text(result)


async def support_turn() -> None:
    print("== 1. a support agent turn (model and tools both through the gateway)")
    ticket = Ticket()  # every call below carries this trace, so Tempo shows one trace
    headers = {**ticket.headers(), **({"X-Task-Id": LIVE_TASK} if LIVE_TASK else {})}
    model = openai.AsyncOpenAI(
        base_url=f"{GATEWAY}/v1", api_key=SUPPORT_KEY, default_headers=headers
    )
    name = LIVE_MODEL or "mock"
    servers = list(LIVE_SERVERS) if LIVE_MODEL else ["orders", "refunds"]
    tools = await function_tools(SUPPORT_KEY, servers, ticket)
    print("   tools offered to the model:", ", ".join(t["function"]["name"] for t in tools))
    # The mock model calls a tool when the message contains "/tool <name> <json>".
    ask = f'Where is my order {ORDER}? /tool orders__lookup {{"order_id": "{ORDER}"}}'
    if LIVE_MODEL:  # a real model decides on its own whether to call the tool
        ask = f"Where is my order {ORDER}? Look it up and tell me its status in one sentence."
    messages: list[Any] = [{"role": "user", "content": ask}]
    first = await model.chat.completions.create(model=name, messages=messages, tools=tools)
    if not first.choices[0].message.tool_calls:
        print(f"   model answers without a tool: {short(first.choices[0].message.content or '')}")
        return
    call = first.choices[0].message.tool_calls[0]
    print(f"   model asks for {call.function.name}({call.function.arguments})")  # type: ignore[union-attr]
    result = await run_tool_call(SUPPORT_KEY, call, ticket)
    print(f"   tool result via the gateway: {short(result)}")
    messages += [
        first.choices[0].message.model_dump(exclude_none=True),
        {"role": "tool", "tool_call_id": call.id, "content": result},
    ]
    final = await model.chat.completions.create(model=name, messages=messages, tools=tools)
    print(f"   model answers: {short(final.choices[0].message.content or '')}")
    print(f"   trace {ticket.trace_id}: the whole turn, gateway -> provider -> tool")
    print("   Grafana: Explore -> Tempo -> search this trace id (http://localhost:3000/explore)")


async def support_cannot_refund() -> None:
    print("== 2. the support team and refunds.issue")
    async with mcp("refunds", SUPPORT_KEY) as client:
        names = [t.name for t in (await client.list_tools()).tools]
        print("   refunds tools support can see:", ", ".join(names))
        refused = await client.call_tool("issue", {"order_id": ORDER, "amount": 20, "reason": "x"})
        print(f"   calling issue by name: is_error={refused.is_error}: {text(refused)}")


async def finance_refund_retried() -> None:
    print("== 3. finance issues a refund; the client retries with the same idempotency key")
    async with mcp("refunds", FINANCE_KEY) as client:
        before = json.loads(text(await client.call_tool("ledger_size", {})))["size"]
        # One key per refund the client means to make (stored 24 h): a rerun of this demo is a
        # new refund, so it gets a new key; only the retry below reuses it.
        key = {"idempotency-key": f"refund-{ORDER}-{uuid.uuid4().hex[:8]}"}
        args = {"order_id": ORDER, "amount": 19.99, "reason": "damaged on arrival"}
        first = await client.call_tool("issue", args, meta=key)
        retry = await client.call_tool("issue", args, meta=key)
        after = json.loads(text(await client.call_tool("ledger_size", {})))["size"]
    print(f"   first call:  {short(text(first), 60)}")
    print(f"   retry:       {short(text(retry), 60)}  (same answer, from the gateway's store)")
    print(f"   refund ledger: {before} -> {after} (one refund, not two)")


async def main() -> None:
    await support_turn()
    if LIVE_MODEL:
        return  # the live run is one ticket; the refund demos stay on the mock
    await support_cannot_refund()
    await finance_refund_retried()


if __name__ == "__main__":
    asyncio.run(main())
