"""Anthropic-compatible endpoint: POST /v1/messages.

Translates the Anthropic Messages wire format to the canonical ChatRequest and back. Point the
Anthropic SDK at the gateway (``base_url="http://gateway:8080"``) with a tenant key and it works
unchanged.
"""

import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_doorway.api.errors import (
    GatewayError,
    anthropic_error_body,
    from_provider_error,
    refuse_unsupported,
)
from agent_doorway.api.policy import apply_policy
from agent_doorway.api.ratelimit import enforce_rate_limit
from agent_doorway.api.streaming import served_headers, sse
from agent_doorway.auth.principal import Principal
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    ProviderError,
    StreamEnd,
    StreamEvent,
    TextDelta,
)
from agent_doorway.reliability.dispatch import Dispatcher

router = APIRouter()


class TextBlock(BaseModel):
    type: Literal["text"]
    text: str


def _text(content: str | list[TextBlock]) -> str:
    return content if isinstance(content, str) else "".join(block.text for block in content)


class AnthropicMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str | list[TextBlock]


# Fields that change the answer and that phase 2 can't honour: refused, never silently dropped.
UNSUPPORTED = ("stop_sequences", "thinking", "tool_choice", "top_k", "top_p")


class MessagesRequest(BaseModel):
    # extra="allow": unknown fields are kept (in model_extra) so to_canonical can check them.
    model_config = ConfigDict(extra="allow")

    model: str
    max_tokens: int = Field(ge=1)  # required by the Anthropic API, so required here too
    messages: list[AnthropicMessage] = Field(min_length=1)
    system: str | list[TextBlock] | None = None
    temperature: float | None = Field(default=None, ge=0, le=1)
    stream: bool = False
    tools: list[Any] | None = None  # refused clearly rather than dropped silently


def to_canonical(body: MessagesRequest) -> ChatRequest:
    if body.tools:
        raise GatewayError(400, "invalid_request", "Tool use is not supported yet.")
    refuse_unsupported(body.model_extra, UNSUPPORTED)
    return ChatRequest(
        model=body.model,
        messages=tuple(Message(role=m.role, content=_text(m.content)) for m in body.messages),
        max_tokens=body.max_tokens,
        system=_text(body.system) if body.system is not None else None,
        temperature=body.temperature,
    )


def message_body(message_id: str, response: ChatResponse) -> dict[str, Any]:
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": response.model,
        "content": [{"type": "text", "text": response.text}],
        "stop_reason": response.stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
        },
    }


async def stream_body(
    events: AsyncGenerator[StreamEvent], message_id: str, model: str
) -> AsyncIterator[str]:
    def emit(event: str, **data: Any) -> str:
        return sse({"type": event, **data}, event=event)

    end: StreamEnd | None = None
    try:
        start: dict[str, Any] = {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }
        yield emit("message_start", message=start)
        yield emit("content_block_start", index=0, content_block={"type": "text", "text": ""})
        async for event in events:
            if isinstance(event, TextDelta):
                delta = {"type": "text_delta", "text": event.text}
                yield emit("content_block_delta", index=0, delta=delta)
            elif isinstance(event, StreamEnd):
                end = event
    except ProviderError as exc:
        # Too late for an HTTP status: the Anthropic stream format has an "error" event for this.
        error = from_provider_error(exc)
        yield sse(anthropic_error_body(error.kind, error.message), event="error")
        return
    finally:
        await events.aclose()
    if end is None:
        return
    yield emit("content_block_stop", index=0)
    # The canonical stream reports usage at the end, so input tokens travel here too.
    usage = {"input_tokens": end.usage.input_tokens, "output_tokens": end.usage.output_tokens}
    yield emit(
        "message_delta", delta={"stop_reason": end.stop_reason, "stop_sequence": None}, usage=usage
    )
    yield emit("message_stop")


@router.post("/v1/messages", response_model=None)
async def messages(
    body: MessagesRequest,
    request: Request,
    principal: Annotated[Principal, Depends(enforce_rate_limit)],
) -> JSONResponse | StreamingResponse:
    canonical, policy_headers = apply_policy(request, principal, to_canonical(body))
    dispatcher: Dispatcher = request.app.state.dispatcher
    message_id = f"msg_{uuid.uuid4().hex}"
    if body.stream:
        events, served = await dispatcher.stream(canonical)
        return StreamingResponse(
            stream_body(events, message_id, served.model),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **served_headers(served), **policy_headers},
        )
    response, served = await dispatcher.complete(canonical)
    return JSONResponse(
        message_body(message_id, response), headers={**served_headers(served), **policy_headers}
    )
