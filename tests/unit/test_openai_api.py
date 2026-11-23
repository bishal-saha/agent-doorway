from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    ProviderError,
    StreamEvent,
)
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter

URL = "/v1/chat/completions"


class RecordingMock(MockProvider):
    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        return await super().complete(request)


class FailingProvider(MockProvider):
    def __init__(self, status: int) -> None:
        self.status = status

    async def complete(self, request: ChatRequest) -> ChatResponse:
        raise ProviderError("mock", self.status, "upstream exploded", retryable=True)

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        raise ProviderError("mock", self.status, "upstream exploded", retryable=True)
        yield  # pragma: no cover - makes this an async generator


def post(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    body.setdefault("model", "mock")
    body.setdefault("messages", [{"role": "user", "content": "where is my order"}])
    return client.post(URL, json=body, headers=headers)


def test_chat_completion_mock(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["id"].startswith("chatcmpl-")
    assert body["object"] == "chat.completion"
    assert body["model"] == "mock"
    choice = body["choices"][0]
    assert choice["message"] == {"role": "assistant", "content": "Mock reply to: where is my order"}
    assert choice["finish_reason"] == "stop"
    assert body["usage"] == {"prompt_tokens": 4, "completion_tokens": 7, "total_tokens": 11}


def test_max_tokens_maps_to_length(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers, max_completion_tokens=2)
    assert response.json()["choices"][0]["finish_reason"] == "length"
    assert response.json()["choices"][0]["message"]["content"] == "Mock reply"


def test_system_messages_become_system(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    mock = RecordingMock()
    client = make_client(ProviderRouter({"mock": mock}))
    messages = [
        {"role": "system", "content": "Be brief."},
        {"role": "developer", "content": [{"type": "text", "text": "Be kind."}]},
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]
    assert post(client, auth_headers, messages=messages).status_code == 200
    sent = mock.requests[0]
    assert sent.system == "Be brief.\n\nBe kind."
    assert [(m.role, m.content) for m in sent.messages] == [("user", "hi")]
    assert sent.max_tokens == 1024  # DEFAULT_MAX_TOKENS when the client sends none


def test_unknown_model_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers, model="claude-sonnet-5-5")  # no anthropic provider here
    assert response.status_code == 404
    assert "claude-sonnet-5-5" in response.json()["error"]["message"]


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": [{"type": "function", "function": {"name": "refund"}}]},
        {"functions": [{"name": "refund"}]},
        {"n": 2},
    ],
)
def test_tools_rejected(client: TestClient, auth_headers: dict[str, str], extra: Any) -> None:
    response = post(client, auth_headers, **extra)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_image_part_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    image = {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}
    response = post(client, auth_headers, messages=[{"role": "user", "content": [image]}])
    assert response.status_code == 400


def test_only_system_messages_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers, messages=[{"role": "system", "content": "hi"}])
    assert response.status_code == 400


def test_validation_error_is_openai_shape(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.post(URL, json={"model": "mock"}, headers=auth_headers)  # no messages
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "messages" in error["message"]


@pytest.mark.parametrize(("upstream", "expected"), [(503, 502), (429, 429), (400, 400)])
def test_provider_error_mapped(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    upstream: int,
    expected: int,
) -> None:
    client = make_client(ProviderRouter({"mock": FailingProvider(upstream)}))
    response = post(client, auth_headers)
    assert response.status_code == expected
    assert "error" in response.json()


@pytest.mark.parametrize(
    "extra",
    [
        {"response_format": {"type": "json_object"}},
        {"stop": ["\n"]},
        {"tool_choice": "auto"},
        {"top_p": 0.5},
        {"logprobs": True},
    ],
)
def test_unsupported_parameters_refused(
    client: TestClient, auth_headers: dict[str, str], extra: Any
) -> None:
    # Dropping these silently would change the answer (JSON mode, stop sequences) with no signal.
    response = post(client, auth_headers, **extra)
    assert response.status_code == 400
    assert next(iter(extra)) in response.json()["error"]["message"]


def test_harmless_or_empty_parameters_accepted(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = post(client, auth_headers, user="agent-7", stop=None, logprobs=False, seed=1)
    assert response.status_code == 200
