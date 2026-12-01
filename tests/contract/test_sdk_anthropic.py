"""The official Anthropic SDK works against the gateway by changing only base_url and api_key."""

from collections.abc import Callable

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.anyio
MESSAGES = [{"role": "user", "content": "where is my order"}]


def sdk(http_client: httpx2.AsyncClient, key: str) -> anthropic.AsyncAnthropic:
    # max_retries=0: a failing test should fail at once, not after the SDK's retry backoff.
    return anthropic.AsyncAnthropic(
        base_url="http://gateway", api_key=key, http_client=http_client, max_retries=0
    )


async def test_anthropic_sdk_create(http_client: httpx2.AsyncClient, test_key: str) -> None:
    message = await sdk(http_client, test_key).messages.create(
        model="mock",
        max_tokens=100,
        messages=MESSAGES,  # type: ignore[arg-type]
    )
    block = message.content[0]
    assert block.type == "text"
    assert block.text == "Mock reply to: where is my order"
    assert message.stop_reason == "end_turn"
    assert (message.usage.input_tokens, message.usage.output_tokens) == (4, 7)


async def test_anthropic_sdk_stream(http_client: httpx2.AsyncClient, test_key: str) -> None:
    async with sdk(http_client, test_key).messages.stream(
        model="mock",
        max_tokens=100,
        messages=MESSAGES,  # type: ignore[arg-type]
    ) as stream:
        text = "".join([chunk async for chunk in stream.text_stream])
        final = await stream.get_final_message()
    assert text == "Mock reply to: where is my order"
    assert final.stop_reason == "end_turn"
    assert (final.usage.input_tokens, final.usage.output_tokens) == (4, 7)


async def test_anthropic_sdk_bad_key_raises_authentication_error(
    http_client: httpx2.AsyncClient,
) -> None:
    with pytest.raises(anthropic.AuthenticationError):
        await sdk(http_client, "dw_bad").messages.create(
            model="mock",
            max_tokens=100,
            messages=MESSAGES,  # type: ignore[arg-type]
        )


async def test_anthropic_sdk_missing_max_tokens_is_bad_request(
    http_client: httpx2.AsyncClient, test_key: str
) -> None:
    # The SDK requires max_tokens itself, so send a raw request through the SDK's client.
    with pytest.raises(anthropic.BadRequestError):
        await sdk(http_client, test_key).post(
            "/v1/messages",
            body={"model": "mock", "messages": MESSAGES},
            cast_to=anthropic.types.Message,
        )


async def test_anthropic_sdk_disallowed_model_raises_permission_denied(
    make_client: Callable[..., TestClient], test_key: str
) -> None:
    app = make_client(policies={"acme": 'models: ["claude-*"]\n'}).app
    http_client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
    with pytest.raises(anthropic.PermissionDeniedError):
        await sdk(http_client, test_key).messages.create(
            model="mock",
            max_tokens=100,
            messages=MESSAGES,  # type: ignore[arg-type]
        )
