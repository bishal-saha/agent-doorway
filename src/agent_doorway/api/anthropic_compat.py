"""Anthropic-compatible endpoint: POST /v1/messages.

Translates the Anthropic Messages wire format to the canonical ChatRequest and back. Point the
Anthropic SDK at the gateway (``base_url="http://gateway:8080"``) with a tenant key and it works
unchanged.
"""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_doorway.api.auth import require_principal
from agent_doorway.api.errors import GatewayError, refuse_unsupported
from agent_doorway.auth.principal import Principal
from agent_doorway.providers.base import ChatRequest, ChatResponse, Message
from agent_doorway.providers.router import ProviderRouter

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


@router.post("/v1/messages")
async def messages(
    body: MessagesRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_principal)],
) -> dict[str, Any]:
    canonical = to_canonical(body)
    providers: ProviderRouter = request.app.state.providers
    response = await providers.resolve(canonical.model).complete(canonical)
    return message_body(f"msg_{uuid.uuid4().hex}", response)
