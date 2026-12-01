"""Output checks: every tool call a model makes is checked before the client sees it.

A call must name a tool the request declared, its arguments must match that tool's schema, and the
team must be allowed to use it (``policy.tools.check_tool_call``). Adapters hand over whole calls,
never fragments, which is what makes this possible on streams too.

A failed check is the model's fault, not the client's, so it is a 502: in a JSON response before
anything is sent, in a stream as the format's error event, after which the stream stops without its
normal terminator so the client can tell the answer is incomplete.
"""

import logging
from collections.abc import AsyncGenerator

from fastapi import Request

from agent_doorway.api.audit import note_block
from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Principal
from agent_doorway.policy.decide import Decision
from agent_doorway.policy.store import PolicyStore
from agent_doorway.policy.tools import check_tool_call
from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    StreamEvent,
    ToolCall,
    ToolCallEvent,
)

log = logging.getLogger(__name__)


class OutputBlocked(Exception):
    """A tool call in a stream failed its check; ``error`` is what the client is told."""

    def __init__(self, error: GatewayError) -> None:
        super().__init__(error.message)
        self.error = error


def _check(request: Request, principal: Principal, sent: ChatRequest, call: ToolCall) -> None:
    store: PolicyStore = request.app.state.policies
    policy = store.get(principal.tenant_slug)
    declared = {tool.name: tool for tool in sent.tools}
    decision: Decision = check_tool_call(
        call, declared, policy, principal.tenant_slug, principal.team_slug
    )
    if decision.allowed:
        return
    rule = decision.rule or "output"
    # The decision message names the tool and the failing place in the arguments, never a value.
    log.warning(
        "output blocked tenant=%s team=%s rule=%s detail=%s",
        principal.tenant_slug,
        principal.team_slug,
        rule,
        decision.message,
    )
    note_block(request, rule)
    message = f"Blocked by policy: rule {rule}."
    raise GatewayError(502, "upstream", message, headers={"X-Doorway-Rules": rule})


def check_response(
    request: Request, principal: Principal, sent: ChatRequest, response: ChatResponse
) -> None:
    for call in response.tool_calls:
        _check(request, principal, sent, call)


async def checked_stream(
    request: Request,
    principal: Principal,
    sent: ChatRequest,
    events: AsyncGenerator[StreamEvent],
) -> AsyncGenerator[StreamEvent]:
    try:
        async for event in events:
            if isinstance(event, ToolCallEvent):
                try:
                    _check(request, principal, sent, event.call)
                except GatewayError as error:
                    raise OutputBlocked(error) from None
            yield event
    finally:
        await events.aclose()
