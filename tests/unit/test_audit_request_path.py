"""Every call through the gateway leaves audit rows; the start row is written before the model is
called, and if it can't be, the call isn't made (fail closed, owner decision 2026-12-01)."""

import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp import Client

from agent_doorway.api.audit import CallAudit, hashed_body
from agent_doorway.audit.chain import AuditRow
from agent_doorway.audit.log import AuditEntry, MemoryAuditLog
from agent_doorway.auth.principal import Principal
from agent_doorway.mcp_proxy.context import ProxyContext, current_proxy
from agent_doorway.mcp_proxy.server import build_server
from agent_doorway.policy.model import Policy, parse_policy
from agent_doorway.providers.base import ChatRequest, ChatResponse, StreamEvent
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from mcp_fixtures import UPSTREAM_URL, Counters, UpstreamFactory, factory_for, serving

CHAT = "/v1/chat/completions"
MARKER = "my-card-is-on-the-fridge"  # a marker that must never reach an audit row
BODY = {"model": "mock", "messages": [{"role": "user", "content": f"hello {MARKER}"}]}
AUDIT_DOWN = "The audit log can't be written right now, so the call was not made. Try again later."


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def chain(log: MemoryAuditLog, tenant: uuid.UUID) -> list[AuditRow]:
    return list(log._chains.get(tenant, []))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class CountingMock(MockProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.calls += 1
        return await super().complete(request)

    def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        return super().stream(request)


class BrokenLog(MemoryAuditLog):
    """Refuses every append (a database that is down)."""

    async def append(self, entry: AuditEntry) -> AuditRow:
        raise ConnectionError("database gone")


class EndsBroken(MemoryAuditLog):
    """Takes start rows, refuses end rows: the database fails while the model is answering."""

    async def append(self, entry: AuditEntry) -> AuditRow:
        if entry.event.endswith(".end"):
            raise ConnectionError("database gone")
        return await super().append(entry)


def test_json_call_writes_start_and_end(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    response = make_client(audit=log).post(
        CHAT, json=BODY, headers={**auth_headers, "X-Task-Id": "ticket-1"}
    )
    assert response.status_code == 200
    start, end = chain(log, test_principal.tenant_id)
    assert (start.event, end.event) == ("call.start", "call.end")
    assert start.call_id == end.call_id is not None
    assert start.team_id == test_principal.team_id
    assert start.key_prefix == test_principal.key_prefix
    assert start.task_id == end.task_id == "ticket-1"
    assert (end.provider, end.model, end.requested_model) == ("mock", "mock", "mock")
    assert end.attempts == 1 and end.fallback is False
    assert end.input_tokens is not None and end.output_tokens is not None
    assert end.cost_micros is not None
    assert end.latency_ms is not None and end.latency_ms >= 0
    assert end.status_code == 200
    assert end.action == "allow"
    assert end.prompt_sha256 is not None and end.response_sha256 is not None


def test_prompt_hash_is_raw_body_sha256(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    raw = json.dumps(BODY, indent=3).encode()  # odd spacing on purpose: the bytes as sent count
    make_client(audit=log).post(
        CHAT, content=raw, headers={**auth_headers, "Content-Type": "application/json"}
    )
    start, end = chain(log, test_principal.tenant_id)
    assert start.prompt_sha256 == end.prompt_sha256 == sha(raw)


def test_json_response_hash_matches_bytes_sent(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    response = make_client(audit=log).post(CHAT, json=BODY, headers=auth_headers)
    assert chain(log, test_principal.tenant_id)[-1].response_sha256 == sha(response.content)


@pytest.mark.parametrize("path", [CHAT, "/v1/messages"])
def test_stream_hash_matches_bytes_sent(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    test_principal: Principal,
    path: str,
) -> None:
    log = MemoryAuditLog()
    body = {**BODY, "stream": True, "max_tokens": 50}
    response = make_client(audit=log).post(path, json=body, headers=auth_headers)
    assert response.status_code == 200
    rows = chain(log, test_principal.tenant_id)
    assert [r.event for r in rows] == ["call.start", "call.end"]
    assert rows[-1].response_sha256 == sha(response.content)
    assert rows[-1].output_tokens is not None


@pytest.mark.anyio
async def test_stream_disconnect_writes_one_end(test_principal: Principal) -> None:
    from fastapi import FastAPI
    from starlette.requests import Request

    log = MemoryAuditLog()
    app = FastAPI()
    app.state.audit = log
    app.state.providers = ProviderRouter({"mock": MockProvider()})
    request = Request({"type": "http", "app": app, "headers": [], "method": "POST"})
    call = CallAudit(
        call_id=uuid.uuid4(), prompt_sha256="0" * 64, requested_model="mock", task=None
    )

    async def body() -> AsyncIterator[str]:
        yield "data: one\n\n"
        yield "data: two\n\n"

    wrapped = hashed_body(body(), request, test_principal, call)
    assert await anext(wrapped) == "data: one\n\n"
    await wrapped.aclose()  # the client went away
    await wrapped.aclose()
    rows = chain(log, test_principal.tenant_id)
    assert [r.event for r in rows] == ["call.end"]
    assert rows[0].response_sha256 == sha(b"data: one\n\n")  # only what was sent


def test_policy_refusal_writes_request_refused(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    client = make_client(audit=log, policies={"acme": 'models: ["claude-*"]\n'})
    response = client.post(CHAT, json=BODY, headers=auth_headers)
    assert response.status_code == 403
    (row,) = chain(log, test_principal.tenant_id)
    assert row.event == "request.refused"
    assert row.action == "block" and row.status_code == 403
    assert row.rules and all(rule.startswith("models") for rule in row.rules)
    assert row.response_sha256 == sha(response.content)


def test_budget_refusal_audited(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    policy = "teams:\n  support:\n    budget:\n      monthly_usd: 0.000001\n"
    client = make_client(audit=log, policies={"acme": policy})
    client.post(CHAT, json=BODY, headers=auth_headers)  # spends the whole budget
    response = client.post(CHAT, json=BODY, headers=auth_headers)
    assert response.status_code == 402
    row = chain(log, test_principal.tenant_id)[-1]
    assert (row.event, row.status_code, row.rules) == ("request.refused", 402, ("budget.exceeded",))


def test_output_block_end_has_block_action(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    body = {
        "model": "mock",
        "messages": [{"role": "user", "content": '/tool lookup {"order_id": 5}'}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "properties": {"order_id": {"type": "string"}},
                    },
                },
            }
        ],
    }
    response = make_client(audit=log).post(CHAT, json=body, headers=auth_headers)
    assert response.status_code == 502
    rows = chain(log, test_principal.tenant_id)
    assert [r.event for r in rows] == ["call.start", "call.end"]
    assert rows[-1].action == "block" and rows[-1].status_code == 502
    assert rows[-1].rules


def test_start_write_fails_503_no_dispatch(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    provider = CountingMock()
    client = make_client(audit=BrokenLog(), router=ProviderRouter({"mock": provider}))
    response = client.post(CHAT, json=BODY, headers=auth_headers)
    assert response.status_code == 503
    assert response.json()["error"]["message"] == AUDIT_DOWN
    assert provider.calls == 0


def test_end_write_fails_answer_delivered(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = EndsBroken()
    response = make_client(audit=log).post(CHAT, json=BODY, headers=auth_headers)
    assert response.status_code == 200
    assert [r.event for r in chain(log, test_principal.tenant_id)] == ["call.start"]


def test_refusal_write_fails_still_refused(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(audit=BrokenLog(), policies={"acme": 'models: ["claude-*"]\n'})
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code == 403


def test_no_prompt_text_in_audit_rows(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    client = make_client(audit=log)
    client.post(CHAT, json=BODY, headers=auth_headers)
    client.post(CHAT, json={**BODY, "stream": True}, headers=auth_headers)
    for row in chain(log, test_principal.tenant_id):
        assert MARKER not in repr(row)


def test_401_and_429_not_audited(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], test_principal: Principal
) -> None:
    log = MemoryAuditLog()
    client = make_client(audit=log, rate_limit_key_per_minute=1)
    assert client.post(CHAT, json=BODY, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code == 200
    assert client.post(CHAT, json=BODY, headers=auth_headers).status_code == 429
    assert [r.event for r in chain(log, test_principal.tenant_id)] == ["call.start", "call.end"]


# --- MCP tool calls -------------------------------------------------------------------------

PRINCIPAL = Principal(uuid.uuid4(), "acme", uuid.uuid4(), "support", uuid.uuid4(), "dw_00000000")
POLICY = parse_policy(
    'teams:\n  support:\n    tools: ["orders.lookup"]\n'
    f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n    timeout_seconds: 0.5\n",
    "acme.yaml",
)


@asynccontextmanager
async def proxy(
    factory: UpstreamFactory, log: Any, policy: Policy = POLICY
) -> AsyncIterator[Client]:
    token = current_proxy.set(
        ProxyContext(PRINCIPAL, policy, "orders", policy.mcp_servers["orders"])
    )
    try:
        async with Client(build_server(factory, audit=log)) as client:
            yield client
    finally:
        current_proxy.reset(token)


@pytest.mark.anyio
async def test_mcp_tool_call_start_end() -> None:
    log = MemoryAuditLog()
    async with serving(Counters()) as http, proxy(factory_for(http), log) as client:
        result = await client.call_tool("lookup", {"order_id": "KO-1"})
    assert not result.is_error
    start, end = chain(log, PRINCIPAL.tenant_id)
    assert (start.event, end.event) == ("tool.start", "tool.end")
    assert start.call_id == end.call_id
    assert (end.tool, end.server, end.action) == ("lookup", "orders", "allow")
    arguments = {"name": "lookup", "arguments": {"order_id": "KO-1"}}
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert start.prompt_sha256 == sha(canonical.encode())
    assert end.response_sha256 is not None
    assert "KO-1" not in repr(end)


@pytest.mark.anyio
async def test_mcp_refused_tool_audited() -> None:
    log = MemoryAuditLog()
    counters = Counters()
    async with serving(counters) as http, proxy(factory_for(http), log) as client:
        result = await client.call_tool("admin_reset", {"why": MARKER})
    assert result.is_error
    (row,) = chain(log, PRINCIPAL.tenant_id)
    assert (row.event, row.tool, row.action) == ("tool.refused", "admin_reset", "block")
    assert row.rules == ("teams.support.tools",)
    assert MARKER not in repr(row)


@pytest.mark.anyio
async def test_mcp_start_fails_tool_error() -> None:
    counters = Counters()
    async with serving(counters) as http, proxy(factory_for(http), BrokenLog()) as client:
        result = await client.call_tool("lookup", {"order_id": "KO-1"})
    assert result.is_error
    assert result.content[0].text == AUDIT_DOWN  # type: ignore[union-attr]


@pytest.mark.anyio
async def test_mcp_full_capture_keeps_call_and_result() -> None:
    from agent_doorway.audit.bodies import MemoryBodyStore

    log = MemoryAuditLog()
    store = MemoryBodyStore(log)
    policy = parse_policy(
        'teams:\n  support:\n    tools: ["orders.lookup"]\n'
        f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n"
        "bodies:\n  capture: full\n",
        "acme.yaml",
    )
    token = current_proxy.set(
        ProxyContext(PRINCIPAL, policy, "orders", policy.mcp_servers["orders"])
    )
    try:
        async with serving(Counters()) as http:
            server = build_server(factory_for(http), audit=log, bodies=store)
            async with Client(server) as client:
                await client.call_tool("lookup", {"order_id": "KO-1"})
    finally:
        current_proxy.reset(token)
    end = chain(log, PRINCIPAL.tenant_id)[-1]
    request, response = sorted(store.bodies, key=lambda b: b.part)
    assert sha(request.content.encode()) == request.sha256 == end.prompt_sha256
    assert sha(response.content.encode()) == response.sha256 == end.response_sha256
    assert "KO-1" in request.content
