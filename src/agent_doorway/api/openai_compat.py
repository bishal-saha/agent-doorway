"""OpenAI-compatible endpoint: POST /v1/chat/completions.

Translates the OpenAI wire format to the canonical ChatRequest and back. Point the OpenAI SDK at
the gateway (``base_url=".../v1"``) with a tenant key and it works unchanged.
"""

import time
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from agent_doorway.api.auth import require_principal
from agent_doorway.api.errors import GatewayError, refuse_unsupported
from agent_doorway.auth.principal import Principal
from agent_doorway.providers.base import ChatRequest, ChatResponse, Message, StopReason
from agent_doorway.providers.router import ProviderRouter

DEFAULT_MAX_TOKENS = 1024

router = APIRouter()


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class OpenAIMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant"]
    content: str | list[TextPart]

    def text(self) -> str:
        if isinstance(self.content, str):
            return self.content
        return "".join(part.text for part in self.content)


class StreamOptions(BaseModel):
    include_usage: bool = False


# Fields that change the answer and that phase 2 can't honour: refused, never silently dropped.
UNSUPPORTED = (
    "response_format",
    "stop",
    "tool_choice",
    "function_call",
    "parallel_tool_calls",
    "top_p",
    "logprobs",
    "top_logprobs",
    "logit_bias",
    "audio",
    "modalities",
    "prediction",
)


class ChatCompletionRequest(BaseModel):
    # extra="allow": unknown fields are kept (in model_extra) so to_canonical can check them.
    model_config = ConfigDict(extra="allow")

    model: str
    messages: list[OpenAIMessage] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    stream: bool = False
    stream_options: StreamOptions | None = None
    n: int = 1
    # Accepted only so we can refuse them clearly: silently dropping tools would be worse.
    tools: list[Any] | None = None
    functions: list[Any] | None = None


FINISH_REASONS: dict[StopReason, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
}


def to_canonical(body: ChatCompletionRequest) -> ChatRequest:
    if body.tools or body.functions:
        raise GatewayError(400, "invalid_request", "Tool calling is not supported yet.")
    if body.n != 1:
        raise GatewayError(400, "invalid_request", "Only n=1 is supported.")
    refuse_unsupported(body.model_extra, UNSUPPORTED)
    # "system" and the newer "developer" role both become the system prompt.
    system = [m.text() for m in body.messages if m.role in ("system", "developer")]
    messages = tuple(
        Message(role=m.role, content=m.text())
        for m in body.messages
        if m.role == "user" or m.role == "assistant"
    )
    if not messages:
        raise GatewayError(400, "invalid_request", "messages must include a user message.")
    return ChatRequest(
        model=body.model,
        messages=messages,
        max_tokens=body.max_completion_tokens or body.max_tokens or DEFAULT_MAX_TOKENS,
        system="\n\n".join(system) or None,
        temperature=body.temperature,
    )


def completion_body(completion_id: str, created: int, response: ChatResponse) -> dict[str, Any]:
    usage = response.usage
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": response.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": response.text},
                "finish_reason": FINISH_REASONS[response.stop_reason],
            }
        ],
        "usage": {
            "prompt_tokens": usage.input_tokens,
            "completion_tokens": usage.output_tokens,
            "total_tokens": usage.input_tokens + usage.output_tokens,
        },
    }


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    principal: Annotated[Principal, Depends(require_principal)],
) -> dict[str, Any]:
    canonical = to_canonical(body)
    providers: ProviderRouter = request.app.state.providers
    provider = providers.resolve(canonical.model)
    response = await provider.complete(canonical)
    return completion_body(f"chatcmpl-{uuid.uuid4().hex}", int(time.time()), response)
