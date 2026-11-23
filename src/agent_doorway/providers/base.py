"""The canonical chat model: the one shape every request and response takes inside the gateway.

Each wire format (OpenAI, Anthropic) is translated into these types at the edge, and each
provider translates out of them. N formats and M providers need N + M translators, not N x M.
Phase 2 is text only; tool calls and images arrive in later phases.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal, Protocol

Role = Literal["user", "assistant"]
StopReason = Literal["end_turn", "max_tokens", "stop_sequence"]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True)
class ChatRequest:
    model: str
    messages: tuple[Message, ...]
    max_tokens: int
    system: str | None = None
    temperature: float | None = None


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


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class StreamEnd:
    stop_reason: StopReason
    usage: Usage


StreamEvent = TextDelta | StreamEnd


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
        """Yield TextDelta events, then exactly one StreamEnd."""
        ...
