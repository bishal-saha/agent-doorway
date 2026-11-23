"""Helpers shared by both endpoints: server-sent events and the X-Doorway-* headers."""

import json
from collections.abc import Mapping
from typing import Any

from agent_doorway.reliability.dispatch import Served


def sse(data: Mapping[str, Any], event: str | None = None) -> str:
    """One SSE record: optional ``event:`` line, one ``data:`` line, blank line."""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data, separators=(',', ':'))}\n\n"


def served_headers(served: Served) -> dict[str, str]:
    """Tell the client which provider and model answered, and after how many tries."""
    return {
        "X-Doorway-Model": served.model,
        "X-Doorway-Provider": served.provider,
        "X-Doorway-Attempts": str(served.attempts),
    }
