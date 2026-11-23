"""Retries, fallback and the breaker, seen through the HTTP API."""

from collections.abc import Callable

import anyio
from fastapi.testclient import TestClient

from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import BreakerConfig, MemoryBreaker

CHAT = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "where is my order"}]


def routed(routes: dict[str, list[str]]) -> ProviderRouter:
    return ProviderRouter({"mock": MockProvider()}, routes=routes)


def test_alias_fallback_headers(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(routed({"smart": ["mock-error-503", "mock"]}))
    response = client.post(
        CHAT, json={"model": "smart", "messages": MESSAGES}, headers=auth_headers
    )
    assert response.status_code == 200
    assert response.headers["x-doorway-model"] == "mock"
    assert response.headers["x-doorway-provider"] == "mock"
    assert response.headers["x-doorway-attempts"] == "4"  # 3 tries on the failing one, then 1


def test_alias_fallback_stream_headers(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(routed({"smart": ["mock-error-503", "mock"]}))
    body = {"model": "smart", "max_tokens": 50, "messages": MESSAGES, "stream": True}
    response = client.post("/v1/messages", json=body, headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["x-doorway-model"] == "mock"
    assert '"model":"mock"' in response.text  # the stream names the model that answered


def test_all_targets_failing_is_502(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = {"model": "mock-error-503", "messages": MESSAGES}
    response = client.post(CHAT, json=body, headers=auth_headers)
    assert response.status_code == 502
    assert response.json()["error"]["type"] == "api_error"


def test_all_breakers_open_is_503(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    breaker = MemoryBreaker(BreakerConfig(failure_threshold=1))
    anyio.run(breaker.record_failure, "mock/mock")
    client = make_client(breaker=breaker)
    response = client.post(CHAT, json={"model": "mock", "messages": MESSAGES}, headers=auth_headers)
    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["error"]["message"]


def test_upstream_429_stays_429(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = {"model": "mock-error-429", "messages": MESSAGES}
    assert client.post(CHAT, json=body, headers=auth_headers).status_code == 429


def test_upstream_404_stays_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = {"model": "mock-error-404", "messages": MESSAGES}
    response = client.post(CHAT, json=body, headers=auth_headers)
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found_error"
