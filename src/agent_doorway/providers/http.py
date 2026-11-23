"""Error handling shared by the HTTP provider adapters."""

import json

import httpx2

from agent_doorway.providers.base import ProviderError

# Statuses where trying again later can succeed (529 is Anthropic's "overloaded").
RETRYABLE_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
# What a response that isn't the JSON we expect raises while we read it.
PARSE_ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError)


def error_message(body: bytes, status: int) -> str:
    """The upstream's own message (both APIs use ``{"error": {"message": ...}}``), if it has one."""
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {status}"
    return str(message)


class HttpProvider:
    """Base for adapters that call an upstream over HTTP with an optional API key."""

    name: str

    def __init__(
        self, api_key: str | None, client: httpx2.AsyncClient, timeout_seconds: float
    ) -> None:
        self._api_key = api_key
        self._client = client
        self._timeout = timeout_seconds

    def _error(self, status: int | None, message: str, retryable: bool) -> ProviderError:
        # Belt and braces: never let the key reach an exception, a log line or a client.
        if self._api_key:
            message = message.replace(self._api_key, "[redacted]")
        return ProviderError(self.name, status, message, retryable)

    def _http_error(self, status: int, body: bytes) -> ProviderError:
        return self._error(status, error_message(body, status), status in RETRYABLE_STATUSES)

    def _network_error(self, exc: httpx2.HTTPError) -> ProviderError:
        # Only the exception type: its text can include the URL and other details.
        return self._error(None, type(exc).__name__, retryable=True)

    def _malformed(self) -> ProviderError:
        # Not JSON, or JSON of the wrong shape (e.g. a wrong base URL serving an HTML page).
        return self._error(None, "malformed upstream response", retryable=False)
