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

from agent_doorway.api.audit import audit_end, audit_start, hashed_body, sha256_hex
from agent_doorway.api.errors import (
    anthropic_error_body,
    from_provider_error,
    refuse_unsupported,
)
from agent_doorway.api.metering import (
    check_budget,
    metered_stream,
    metering_headers,
    record_response,
    task_id,
)
from agent_doorway.api.output import OutputBlocked, check_response, checked_stream
from agent_doorway.api.policy import apply_policy
from agent_doorway.api.ratelimit import enforce_rate_limit
from agent_doorway.api.streaming import served_headers, sse
from agent_doorway.api.tool_wire import (
    bad_request,
    check_depth,
    check_input_schema,
    compact_json,
    validate_tool_name,
)
from agent_doorway.auth.principal import Principal
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    ProviderError,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    ToolDef,
    ToolResult,
)
from agent_doorway.reliability.dispatch import Dispatcher

router = APIRouter()


class TextBlock(BaseModel):
    type: Literal["text"]
    text: str


class ToolUseBlock(BaseModel):
    type: Literal["tool_use"]
    id: str
    name: str
    input: dict[str, Any]


class ToolResultBlock(BaseModel):
    type: Literal["tool_result"]
    tool_use_id: str
    content: str | list[TextBlock] = ""
    is_error: bool = False


# Any other block type (images, documents, thinking) fails validation: a clear 400.
ContentBlock = Annotated[TextBlock | ToolUseBlock | ToolResultBlock, Field(discriminator="type")]


def _text(content: str | list[TextBlock]) -> str:
    return content if isinstance(content, str) else "".join(block.text for block in content)


class AnthropicMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str | list[ContentBlock]


class AnthropicTool(BaseModel):
    # Server tools (web search, code execution...) carry a versioned `type`; custom tools don't.
    type: str | None = None
    name: str
    description: str | None = None
    input_schema: dict[str, Any] | None = None


class AnthropicToolChoice(BaseModel):
    type: Literal["auto", "any", "none", "tool"]
    name: str | None = None
    disable_parallel_tool_use: bool | None = None


# Fields that change the answer and that the gateway can't honour yet: refused, never dropped.
UNSUPPORTED = ("stop_sequences", "thinking", "top_k", "top_p")


class MessagesRequest(BaseModel):
    # extra="allow": unknown fields are kept (in model_extra) so to_canonical can check them.
    model_config = ConfigDict(extra="allow")

    model: str
    max_tokens: int = Field(ge=1)  # required by the Anthropic API, so required here too
    messages: list[AnthropicMessage] = Field(min_length=1)
    system: str | list[TextBlock] | None = None
    temperature: float | None = Field(default=None, ge=0, le=1)
    stream: bool = False
    tools: list[AnthropicTool] | None = None
    tool_choice: AnthropicToolChoice | None = None


def _tool(index: int, tool: AnthropicTool) -> ToolDef:
    where = f"tools[{index}]"
    if tool.type not in (None, "custom"):
        raise bad_request(f"{where}: only custom tools are supported, not server tools.")
    name = validate_tool_name(tool.name, f"{where}.name")
    if tool.input_schema is None:
        raise bad_request(f"{where}.input_schema: required for a custom tool.")
    check_input_schema(tool.input_schema, f"{where}.input_schema")
    return ToolDef(name, tool.description, tool.input_schema)


def _choice(choice: AnthropicToolChoice | None) -> ToolChoice | None:
    if choice is None:
        return None
    if choice.disable_parallel_tool_use:
        raise bad_request("'disable_parallel_tool_use' is not supported yet.")
    if choice.type == "tool":
        if choice.name is None:
            raise bad_request("tool_choice.name: required when type is 'tool'.")
        return ToolChoice("tool", validate_tool_name(choice.name, "tool_choice.name"))
    return ToolChoice(choice.type)


def _message(index: int, m: AnthropicMessage, open_calls: set[str]) -> Message:
    """One turn. tool_use blocks belong to assistant turns, tool_result blocks to user turns, and a
    result must answer a tool_use from the assistant turn just before it."""
    if isinstance(m.content, str):
        return Message(m.role, m.content)
    texts: list[str] = []
    calls: list[ToolCall] = []
    results: list[ToolResult] = []
    for j, block in enumerate(m.content):
        where = f"messages[{index}].content[{j}]"
        if isinstance(block, TextBlock):
            texts.append(block.text)
        elif isinstance(block, ToolUseBlock):
            if m.role != "assistant":
                raise bad_request(f"{where}: tool_use blocks belong in assistant messages.")
            check_depth(block.input, f"{where}.input")
            name = validate_tool_name(block.name, f"{where}.name")
            calls.append(ToolCall(block.id, name, block.input))
        else:
            if m.role != "user":
                raise bad_request(f"{where}: tool_result blocks belong in user messages.")
            if block.tool_use_id not in open_calls:
                raise bad_request(
                    f"{where}.tool_use_id does not match a tool_use in the preceding "
                    "assistant message."
                )
            results.append(ToolResult(block.tool_use_id, _text(block.content), block.is_error))
    return Message(m.role, "".join(texts), tool_calls=tuple(calls), tool_results=tuple(results))


def to_canonical(body: MessagesRequest) -> ChatRequest:
    refuse_unsupported(body.model_extra, UNSUPPORTED)
    tools = tuple(_tool(i, tool) for i, tool in enumerate(body.tools or ()))
    messages: list[Message] = []
    open_calls: set[str] = set()
    for index, m in enumerate(body.messages):
        message = _message(index, m, open_calls)
        open_calls = {call.id for call in message.tool_calls}
        messages.append(message)
    return ChatRequest(
        model=body.model,
        messages=tuple(messages),
        max_tokens=body.max_tokens,
        system=_text(body.system) if body.system is not None else None,
        temperature=body.temperature,
        tools=tools,
        tool_choice=_choice(body.tool_choice),
    )


def tool_use_block(call: ToolCall) -> dict[str, Any]:
    return {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}


def _content(response: ChatResponse) -> list[dict[str, Any]]:
    # A turn that only calls tools has no text block, as in the Anthropic API.
    text = (
        [{"type": "text", "text": response.text}]
        if response.text or not response.tool_calls
        else []
    )
    return text + [tool_use_block(call) for call in response.tool_calls]


def message_body(message_id: str, response: ChatResponse) -> dict[str, Any]:
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": response.model,
        "content": _content(response),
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
        # Blocks are numbered across text and tool calls; a text block opens with its first text
        # and closes before a tool block opens.
        index, text_open = 0, False
        async for event in events:
            if isinstance(event, TextDelta):
                if not text_open:
                    block = {"type": "text", "text": ""}
                    yield emit("content_block_start", index=index, content_block=block)
                    text_open = True
                delta = {"type": "text_delta", "text": event.text}
                yield emit("content_block_delta", index=index, delta=delta)
            elif isinstance(event, ToolCallEvent):
                if text_open:
                    yield emit("content_block_stop", index=index)
                    index, text_open = index + 1, False
                # The input arrives in the delta below, as in the Anthropic stream format.
                tool_block: dict[str, Any] = {**tool_use_block(event.call), "input": {}}
                yield emit("content_block_start", index=index, content_block=tool_block)
                delta = {
                    "type": "input_json_delta",
                    "partial_json": compact_json(event.call.arguments),
                }
                yield emit("content_block_delta", index=index, delta=delta)
                yield emit("content_block_stop", index=index)
                index += 1
            elif isinstance(event, StreamEnd):
                end = event
    except ProviderError as exc:
        # Too late for an HTTP status: the Anthropic stream format has an "error" event for this.
        error = from_provider_error(exc)
        yield sse(anthropic_error_body(error.kind, error.message), event="error")
        return
    except OutputBlocked as blocked:
        # A tool call failed its output check: same in-stream error, no normal terminator.
        yield sse(anthropic_error_body(blocked.error.kind, blocked.error.message), event="error")
        return
    finally:
        await events.aclose()
    if end is None:
        return
    if text_open:
        yield emit("content_block_stop", index=index)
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
    task = task_id(request)
    canonical, policy_headers = apply_policy(request, principal, to_canonical(body))
    policy_headers = {**policy_headers, **await check_budget(request, principal, body.model)}
    call = await audit_start(request, principal, body.model, task, policy_headers)
    dispatcher: Dispatcher = request.app.state.dispatcher
    message_id = f"msg_{uuid.uuid4().hex}"
    if body.stream:
        events, served = await dispatcher.stream(canonical)
        call.served = served
        events = checked_stream(request, principal, canonical, events)
        events = metered_stream(
            request, principal, body.model, served, task, events, canonical.max_tokens
        )
        policy_headers = {**policy_headers, **metering_headers(None, task)}
        return StreamingResponse(
            hashed_body(stream_body(events, message_id, served.model), request, principal, call),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **served_headers(served), **policy_headers},
        )
    response, served = await dispatcher.complete(canonical)
    call.served = served
    # Recorded before the output check: a call the gateway blocks was still made (and billed).
    usage = await record_response(request, principal, body.model, served, response.usage, task)
    check_response(request, principal, canonical, response)
    policy_headers = {**policy_headers, **metering_headers(usage, task)}
    out = JSONResponse(
        message_body(message_id, response), headers={**served_headers(served), **policy_headers}
    )
    sent = bytes(out.body)
    await audit_end(request, principal, call, out.status_code, sha256_hex(sent), sent)
    return out
