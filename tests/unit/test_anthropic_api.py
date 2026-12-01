from typing import Any

import pytest
from fastapi.testclient import TestClient

URL = "/v1/messages"


def post(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    body.setdefault("model", "mock")
    body.setdefault("max_tokens", 100)
    body.setdefault("messages", [{"role": "user", "content": "where is my order"}])
    return client.post(URL, json=body, headers=headers)


def test_messages_mock(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["id"].startswith("msg_")
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["model"] == "mock"
    assert body["content"] == [{"type": "text", "text": "Mock reply to: where is my order"}]
    assert body["stop_reason"] == "end_turn"
    assert body["stop_sequence"] is None
    assert body["usage"] == {"input_tokens": 4, "output_tokens": 7}


def test_messages_missing_key_anthropic_shape(client: TestClient) -> None:
    response = post(client, {})
    assert response.status_code == 401
    assert response.json() == {
        "type": "error",
        "error": {"type": "authentication_error", "message": "Invalid API key."},
    }


def test_messages_requires_max_tokens(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}
    response = client.post(URL, json=body, headers=auth_headers)
    assert response.status_code == 400
    assert response.json()["type"] == "error"
    assert "max_tokens" in response.json()["error"]["message"]


def test_text_blocks_accepted(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(
        client,
        auth_headers,
        system=[{"type": "text", "text": "Be brief."}],
        messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
    )
    assert response.status_code == 200
    assert response.json()["content"][0]["text"] == "Mock reply to: hello"
    assert response.json()["usage"]["input_tokens"] == 3  # "Be brief." + "hello"


def test_image_block_rejected(client: TestClient, auth_headers: dict[str, str]) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}}
    response = post(client, auth_headers, messages=[{"role": "user", "content": [image]}])
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_custom_tool_without_input_schema_rejected(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = post(client, auth_headers, tools=[{"name": "refund"}])
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "tools[0].input_schema: required for a custom tool."
    )


@pytest.mark.parametrize("max_tokens", [0, -1])
def test_max_tokens_must_be_positive(
    client: TestClient, auth_headers: dict[str, str], max_tokens: int
) -> None:
    assert post(client, auth_headers, max_tokens=max_tokens).status_code == 400


@pytest.mark.parametrize(
    "extra",
    [
        {"stop_sequences": ["END"]},
        {"thinking": {"type": "enabled", "budget_tokens": 1024}},
        {"top_k": 5},
        {"top_p": 0.5},
    ],
)
def test_unsupported_parameters_refused(
    client: TestClient, auth_headers: dict[str, str], extra: Any
) -> None:
    response = post(client, auth_headers, **extra)
    assert response.status_code == 400
    assert next(iter(extra)) in response.json()["error"]["message"]


def test_metadata_accepted(client: TestClient, auth_headers: dict[str, str]) -> None:
    assert post(client, auth_headers, metadata={"user_id": "u-1"}).status_code == 200
