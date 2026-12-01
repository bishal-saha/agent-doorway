"""OpenAI-compatible endpoint: POST /v1/chat/completions.

Translates the OpenAI wire format to the canonical ChatRequest and back. Point the OpenAI SDK at
the gateway (``base_url=".../v1"``) with a tenant key and it works unchanged.
"""

import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import replace
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_doorway.api.audit import audit_end, audit_start, hashed_body, sha256_hex
from agent_doorway.api.errors import (
    from_provider_error,
    openai_error_body,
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
    EMPTY_OBJECT_SCHEMA,
    bad_request,
    check_input_schema,
    compact_json,
    parse_arguments,
    validate_tool_name,
)
from agent_doorway.auth.principal import Principal
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    ProviderError,
    StopReason,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    ToolDef,
    ToolResult,
    Usage,
)
from agent_doorway.reliability.dispatch import Dispatcher

DEFAULT_MAX_TOKENS = 1024

router = APIRouter()


class TextPart(BaseModel):
    type: Literal["text"]
    text: str


class ToolCallFunction(BaseModel):
    name: str
    arguments: str  # a JSON object, as a string


class OpenAIToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: ToolCallFunction


class OpenAIMessage(BaseModel):
    role: Literal["system", "developer", "user", "assistant", "tool"]
    # None is allowed for an assistant message that only calls tools.
    content: str | list[TextPart] | None = None
    tool_calls: list[OpenAIToolCall] | None = None  # assistant messages
    tool_call_id: str | None = None  # "tool" messages: which call this is the result of

    def text(self) -> str:
        if self.content is None:
            return ""
        if isinstance(self.content, str):
            return self.content
        return "".join(part.text for part in self.content)


class ToolFunction(BaseModel):
    name: str
    description: str | None = None
    parameters: dict[str, Any] | None = None


class OpenAITool(BaseModel):
    type: Literal["function"]
    function: ToolFunction


class FunctionName(BaseModel):
    name: str


class NamedToolChoice(BaseModel):
    type: Literal["function"]
    function: FunctionName


class StreamOptions(BaseModel):
    include_usage: bool = False


# Fields that change the answer and that phase 2 can't honour: refused, never silently dropped.
UNSUPPORTED = (
    "response_format",
    "stop",
    "function_call",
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
    tools: list[OpenAITool] | None = None
    tool_choice: Literal["auto", "none", "required"] | NamedToolChoice | None = None
    parallel_tool_calls: bool | None = None
    # The legacy predecessor of `tools`: accepted only so it can be refused clearly.
    functions: list[Any] | None = None


FINISH_REASONS: dict[StopReason, str] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}

CHOICES: dict[str, ToolChoice] = {
    "auto": ToolChoice("auto"),
    "none": ToolChoice("none"),
    "required": ToolChoice("any"),
}


def _tool(index: int, tool: OpenAITool) -> ToolDef:
    where = f"tools[{index}].function"
    name = validate_tool_name(tool.function.name, f"{where}.name")
    schema = tool.function.parameters or dict(EMPTY_OBJECT_SCHEMA)
    check_input_schema(schema, f"{where}.parameters")
    return ToolDef(name, tool.function.description, schema)


def _choice(choice: str | NamedToolChoice | None) -> ToolChoice | None:
    if choice is None:
        return None
    if isinstance(choice, NamedToolChoice):
        return ToolChoice("tool", validate_tool_name(choice.function.name, "tool_choice"))
    return CHOICES[choice]


def _calls(index: int, message: OpenAIMessage) -> tuple[ToolCall, ...]:
    calls = []
    for j, call in enumerate(message.tool_calls or ()):
        where = f"messages[{index}].tool_calls[{j}].function"
        name = validate_tool_name(call.function.name, f"{where}.name")
        calls.append(
            ToolCall(call.id, name, parse_arguments(call.function.arguments, f"{where}.arguments"))
        )
    return tuple(calls)


def _messages(body: ChatCompletionRequest) -> tuple[Message, ...]:
    """User and assistant turns; consecutive "tool" messages become one user turn of results.

    A "tool" message must answer a call made by the assistant message just before it: that is the
    order the OpenAI API requires, and the order every provider needs to pair results with calls.
    """
    messages: list[Message] = []
    open_calls: set[str] = set()  # ids the latest assistant message called
    previous_was_tool = False
    for index, m in enumerate(body.messages):
        if m.role in ("system", "developer"):
            continue
        if m.role == "tool":
            if m.tool_call_id is None or m.tool_call_id not in open_calls:
                raise bad_request(
                    f"messages[{index}].tool_call_id does not match a tool call in the "
                    "preceding assistant message."
                )
            result = ToolResult(m.tool_call_id, m.text())
            if previous_was_tool:
                last = messages[-1]
                messages[-1] = replace(last, tool_results=(*last.tool_results, result))
            else:
                messages.append(Message("user", "", tool_results=(result,)))
            previous_was_tool = True
            continue
        previous_was_tool = False
        if m.role == "assistant":
            calls = _calls(index, m)
            open_calls = {call.id for call in calls}
            messages.append(Message("assistant", m.text(), tool_calls=calls))
        else:
            open_calls = set()
            messages.append(Message("user", m.text()))
    return tuple(messages)


def to_canonical(body: ChatCompletionRequest) -> ChatRequest:
    if body.functions:
        raise bad_request("'functions' is not supported: use 'tools'.")
    if body.n != 1:
        raise bad_request("Only n=1 is supported.")
    refuse_unsupported(body.model_extra, UNSUPPORTED)
    if body.parallel_tool_calls is False:
        raise bad_request("'parallel_tool_calls': false is not supported yet.")
    tools = tuple(_tool(i, tool) for i, tool in enumerate(body.tools or ()))
    # "system" and the newer "developer" role both become the system prompt.
    system = [m.text() for m in body.messages if m.role in ("system", "developer")]
    messages = _messages(body)
    if not messages:
        raise bad_request("messages must include a user message.")
    return ChatRequest(
        model=body.model,
        messages=messages,
        max_tokens=body.max_completion_tokens or body.max_tokens or DEFAULT_MAX_TOKENS,
        system="\n\n".join(system) or None,
        temperature=body.temperature,
        tools=tools,
        tool_choice=_choice(body.tool_choice),
    )


def call_body(call: ToolCall) -> dict[str, Any]:
    return {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": compact_json(call.arguments)},
    }


def usage_body(usage: Usage) -> dict[str, int]:
    return {
        "prompt_tokens": usage.input_tokens,
        "completion_tokens": usage.output_tokens,
        "total_tokens": usage.input_tokens + usage.output_tokens,
    }


def _assistant_message(response: ChatResponse) -> dict[str, Any]:
    if not response.tool_calls:
        return {"role": "assistant", "content": response.text}
    # The OpenAI format uses null content for a turn that only calls tools.
    return {
        "role": "assistant",
        "content": response.text or None,
        "tool_calls": [call_body(call) for call in response.tool_calls],
    }


def completion_body(completion_id: str, created: int, response: ChatResponse) -> dict[str, Any]:
    return {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": response.model,
        "choices": [
            {
                "index": 0,
                "message": _assistant_message(response),
                "finish_reason": FINISH_REASONS[response.stop_reason],
            }
        ],
        "usage": usage_body(response.usage),
    }


async def stream_body(
    events: AsyncGenerator[StreamEvent],
    completion_id: str,
    created: int,
    model: str,
    include_usage: bool,
) -> AsyncIterator[str]:
    def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
        return {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    end: StreamEnd | None = None
    calls = 0  # tool calls are numbered by "index" within this response
    try:
        yield sse(chunk({"role": "assistant", "content": ""}))
        async for event in events:
            if isinstance(event, TextDelta):
                yield sse(chunk({"content": event.text}))
            elif isinstance(event, ToolCallEvent):
                # The whole call in one chunk: allowed by the format, and the gateway has already
                # assembled (and, from step 6, checked) it.
                yield sse(chunk({"tool_calls": [{"index": calls, **call_body(event.call)}]}))
                calls += 1
            elif isinstance(event, StreamEnd):
                end = event
    except ProviderError as exc:
        # Too late for an HTTP status: report in the stream and stop without [DONE], so the
        # client can tell the answer is incomplete.
        error = from_provider_error(exc)
        yield sse(openai_error_body(error.kind, error.message))
        return
    except OutputBlocked as blocked:
        # A tool call failed its output check: same in-stream error, no normal terminator.
        yield sse(openai_error_body(blocked.error.kind, blocked.error.message))
        return
    finally:
        await events.aclose()
    if end is None:
        return
    yield sse(chunk({}, FINISH_REASONS[end.stop_reason]))
    if include_usage:
        usage_chunk = {**chunk({}), "choices": [], "usage": usage_body(end.usage)}
        yield sse(usage_chunk)
    yield "data: [DONE]\n\n"


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    principal: Annotated[Principal, Depends(enforce_rate_limit)],
) -> JSONResponse | StreamingResponse:
    task = task_id(request)
    canonical, policy_headers = apply_policy(request, principal, to_canonical(body))
    policy_headers = {**policy_headers, **await check_budget(request, principal, body.model)}
    call = await audit_start(request, principal, body.model, task, policy_headers)
    dispatcher: Dispatcher = request.app.state.dispatcher
    completion_id, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())
    if body.stream:
        events, served = await dispatcher.stream(canonical)
        call.served = served
        events = checked_stream(request, principal, canonical, events)
        events = metered_stream(
            request, principal, body.model, served, task, events, canonical.max_tokens
        )
        policy_headers = {**policy_headers, **metering_headers(None, task)}
        include_usage = body.stream_options is not None and body.stream_options.include_usage
        return StreamingResponse(
            hashed_body(
                stream_body(events, completion_id, created, served.model, include_usage),
                request,
                principal,
                call,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", **served_headers(served), **policy_headers},
        )
    response, served = await dispatcher.complete(canonical)
    call.served = served
    # Recorded before the output check: a call the gateway blocks was still made (and billed).
    usage = await record_response(request, principal, body.model, served, response.usage, task)
    check_response(request, principal, canonical, response)
    policy_headers = {**policy_headers, **metering_headers(usage, task)}
    body_out = completion_body(completion_id, created, response)
    out = JSONResponse(body_out, headers={**served_headers(served), **policy_headers})
    sent = bytes(out.body)
    await audit_end(request, principal, call, out.status_code, sha256_hex(sent), sent)
    return out
