"""Rate limiting: the shared behaviour on the memory limiter, and the HTTP 429."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace

import anyio
import pytest
from fastapi.testclient import TestClient

from agent_doorway.auth.principal import Principal
from agent_doorway.reliability.ratelimit import MemoryLimiter, RateLimiter
from shared_ratelimit import ALL

CHAT = "/v1/chat/completions"
CHAT_BODY = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("check", ALL, ids=lambda check: check.__name__)
def test_memory_limiter(check: Callable[..., Awaitable[None]]) -> None:
    now = [1000.0]

    def make() -> RateLimiter:
        return MemoryLimiter(clock=lambda: now[0])

    async def advance(seconds: float) -> None:
        now[0] += seconds

    anyio.run(check, make, advance)


def test_rate_limited_429_with_retry_after(
    make_client: Callable[..., TestClient], test_key: str
) -> None:
    client = make_client(rate_limit_key_per_minute=2)
    headers = {"x-api-key": test_key}
    codes = [client.post(CHAT, json=CHAT_BODY, headers=headers).status_code for _ in range(2)]
    assert codes == [200, 200]
    refused = client.post(CHAT, json=CHAT_BODY, headers=headers)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) >= 1
    assert refused.json()["error"]["type"] == "rate_limit_error"

    body = {"model": "mock", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    anthropic = client.post("/v1/messages", json=body, headers=headers)
    assert anthropic.status_code == 429
    assert anthropic.json()["type"] == "error"


def test_tenant_limit_applies_across_keys(
    make_client: Callable[..., TestClient], test_principal: Principal
) -> None:
    second = replace(test_principal, key_id=uuid.uuid4(), key_prefix="dw_11111111")
    client = make_client(
        keys={"key-one": test_principal, "key-two": second},
        rate_limit_key_per_minute=100,
        rate_limit_tenant_per_minute=2,
    )
    assert client.post(CHAT, json=CHAT_BODY, headers={"x-api-key": "key-one"}).status_code == 200
    assert client.post(CHAT, json=CHAT_BODY, headers={"x-api-key": "key-two"}).status_code == 200
    assert client.post(CHAT, json=CHAT_BODY, headers={"x-api-key": "key-two"}).status_code == 429


def test_zero_disables(make_client: Callable[..., TestClient], test_key: str) -> None:
    client = make_client(rate_limit_key_per_minute=0, rate_limit_tenant_per_minute=0)
    headers = {"x-api-key": test_key}
    codes = {client.post(CHAT, json=CHAT_BODY, headers=headers).status_code for _ in range(5)}
    assert codes == {200}


def test_unauthenticated_not_counted(make_client: Callable[..., TestClient], test_key: str) -> None:
    # Auth runs first: a flood of bad keys can't use up a real key's or tenant's budget.
    client = make_client(rate_limit_tenant_per_minute=1)
    for _ in range(3):
        assert client.post(CHAT, json=CHAT_BODY, headers={"x-api-key": "bad"}).status_code == 401
    assert client.post(CHAT, json=CHAT_BODY, headers={"x-api-key": test_key}).status_code == 200
