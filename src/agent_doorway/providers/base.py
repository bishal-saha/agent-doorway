"""The canonical chat model: the one shape every request and response takes inside the gateway.

Each wire format (OpenAI, Anthropic) is translated into these types at the edge, and each
provider translates out of them. N formats and M providers need N + M translators, not N x M.
Text and tool calls (phase 5); images are not supported yet.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Role = Literal["user", "assistant"]
StopReason = Literal["end_turn", "max_tokens", "stop_sequence", "tool_use"]


@dataclass(frozen=True)
class ToolDef:
    """A tool the client offers the model. ``input_schema`` is a JSON Schema for its arguments."""

    name: str
    description: str | None
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class ToolChoice:
    """auto: the model decides; any: it must call some tool; none: it must not; tool: this one."""

    mode: Literal["auto", "any", "none", "tool"]
    name: str | None = None

    def __post_init__(self) -> None:
        if (self.mode == "tool") != (self.name is not None):
            raise ValueError("a tool name is required for mode 'tool' and only for it")


@dataclass(frozen=True)
class ToolCall:
    """The model asking for a tool to be run. Arguments are already parsed from JSON."""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    """What the client sends back after running a tool. ``call_id`` names the ToolCall."""

    call_id: str
    content: str
    is_error: bool = False


@dataclass(frozen=True)
class Message:
    role: Role
    content: str  # may be "" when the message only carries tool calls or results
    tool_calls: tuple[ToolCall, ...] = ()  # assistant messages only
    tool_results: tuple[ToolResult, ...] = ()  # user messages only


@dataclass(frozen=True)
class ChatRequest:
    model: str
    messages: tuple[Message, ...]
    max_tokens: int
    system: str | None = None
    temperature: float | None = None
    tools: tuple[ToolDef, ...] = ()
    tool_choice: ToolChoice | None = None


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ChatResponse:
    model: str
    text: str
    stop_reason: StopReason
    usage: Usage
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class StreamStart:
    """The input token count, from a provider that reports it when a stream starts (Anthropic).

    Sent just before the first content event, never earlier, so retries and fallback (which end
    at a stream's first event) still cover everything up to the first content. Used to charge a
    stream that is cut short before its ``StreamEnd`` (ADR 0008). Not every provider sends it.
    """

    input_tokens: int


@dataclass(frozen=True)
class StreamEnd:
    stop_reason: StopReason
    usage: Usage


@dataclass(frozen=True)
class ToolCallEvent:
    """One complete tool call. Adapters buffer the upstream fragments, so a call is never partial:
    that is what lets the gateway check a call before the client sees it."""

    call: ToolCall


StreamEvent = StreamStart | TextDelta | ToolCallEvent | StreamEnd


class ProviderError(Exception):
    """An upstream call failed. ``status`` is the upstream HTTP status, or None for network errors.

    ``retryable`` tells phase 3's retry logic whether trying again could help.
    The message must never contain credentials.
    """

    def __init__(self, provider: str, status: int | None, message: str, retryable: bool) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.message = message
        self.retryable = retryable


class Provider(Protocol):
    name: str

    async def complete(self, request: ChatRequest) -> ChatResponse: ...

    def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        """Yield TextDelta and ToolCallEvent events, then exactly one StreamEnd."""
        ...
