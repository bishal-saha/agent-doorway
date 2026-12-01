"""The official OpenAI SDK works against the gateway by changing only base_url and api_key."""

from collections.abc import Callable

import httpx2
import openai
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.anyio
MESSAGES = [{"role": "user", "content": "where is my order"}]


def sdk(http_client: httpx2.AsyncClient, key: str) -> openai.AsyncOpenAI:
    # max_retries=0: a failing test should fail at once, not after the SDK's retry backoff.
    return openai.AsyncOpenAI(
        base_url="http://gateway/v1", api_key=key, http_client=http_client, max_retries=0
    )


async def test_openai_sdk_create(http_client: httpx2.AsyncClient, test_key: str) -> None:
    completion = await sdk(http_client, test_key).chat.completions.create(
        model="mock",
        messages=MESSAGES,  # type: ignore[arg-type]
    )
    assert completion.choices[0].message.content == "Mock reply to: where is my order"
    assert completion.choices[0].finish_reason == "stop"
    assert completion.usage is not None
    assert completion.usage.total_tokens == 11


async def test_openai_sdk_stream(http_client: httpx2.AsyncClient, test_key: str) -> None:
    stream = await sdk(http_client, test_key).chat.completions.create(
        model="mock",
        messages=MESSAGES,  # type: ignore[arg-type]
        stream=True,
        stream_options={"include_usage": True},
    )
    text, usage = "", None
    async for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            text += chunk.choices[0].delta.content
        usage = chunk.usage or usage
    assert text == "Mock reply to: where is my order"
    assert usage is not None
    assert usage.completion_tokens == 7


async def test_openai_sdk_bad_key_raises_authentication_error(
    http_client: httpx2.AsyncClient,
) -> None:
    with pytest.raises(openai.AuthenticationError):
        await sdk(http_client, "dw_bad").chat.completions.create(
            model="mock",
            messages=MESSAGES,  # type: ignore[arg-type]
        )


async def test_openai_sdk_unknown_model_raises_not_found(
    http_client: httpx2.AsyncClient, test_key: str
) -> None:
    with pytest.raises(openai.NotFoundError):
        await sdk(http_client, test_key).chat.completions.create(
            model="claude-sonnet-5-5",
            messages=MESSAGES,  # type: ignore[arg-type]
        )


async def test_openai_sdk_disallowed_model_raises_permission_denied(
    make_client: Callable[..., TestClient], test_key: str
) -> None:
    app = make_client(policies={"acme": 'models: ["claude-*"]\n'}).app
    http_client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
    with pytest.raises(openai.PermissionDeniedError):
        await sdk(http_client, test_key).chat.completions.create(
            model="mock",
            messages=MESSAGES,  # type: ignore[arg-type]
        )
