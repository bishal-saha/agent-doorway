"""One W3C trace per support ticket, so the gateway puts every call of the ticket (model calls
and MCP tool calls) in the same trace. The agent sends the header itself; it needs no SDK."""

import secrets


class Ticket:
    def __init__(self) -> None:
        self.trace_id = secrets.token_hex(16)
        self._parent = secrets.token_hex(8)  # the agent's own (unrecorded) span

    def headers(self) -> dict[str, str]:
        return {"traceparent": f"00-{self.trace_id}-{self._parent}-01"}
