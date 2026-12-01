"""Gateway errors, rendered in the error shape of whichever API the client is speaking.

The OpenAI SDK expects ``{"error": {...}}`` and the Anthropic SDK expects
``{"type": "error", "error": {...}}``. Both pick their exception class from the HTTP status, so the
status matters most; the body gives a readable message.
"""

import logging
from typing import Any, Literal

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from agent_doorway.providers.base import ProviderError
from agent_doorway.providers.router import UnknownModel
from agent_doorway.reliability.dispatch import AllTargetsFailed

log = logging.getLogger(__name__)

ErrorKind = Literal[
    "authentication",
    "permission",
    "invalid_request",
    "not_found",
    "rate_limit",
    "budget",
    "upstream",
    "audit_unavailable",
    "conflict",
]

_TYPES: dict[ErrorKind, str] = {
    "authentication": "authentication_error",
    "permission": "permission_error",
    "invalid_request": "invalid_request_error",
    "not_found": "not_found_error",
    "rate_limit": "rate_limit_error",
    "budget": "budget_exceeded_error",
    "upstream": "api_error",
    "audit_unavailable": "api_error",
    "conflict": "conflict_error",
}


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        kind: ErrorKind,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.message = message
        self.headers = headers  # e.g. Retry-After on a 429


def refuse_unsupported(extra: dict[str, Any] | None, names: tuple[str, ...]) -> None:
    """400 for request fields that would change the answer but that the gateway can't honour yet.

    Dropping them silently (JSON mode, stop sequences, ...) would return a different answer than
    the client asked for, with no signal. Empty values (None, False, []) are fine.
    """
    for name in names:
        if (extra or {}).get(name) not in (None, False, [], {}):
            raise GatewayError(400, "invalid_request", f"'{name}' is not supported yet.")


def openai_error_body(kind: ErrorKind, message: str) -> dict[str, Any]:
    return {"error": {"message": message, "type": _TYPES[kind], "param": None, "code": None}}


def anthropic_error_body(kind: ErrorKind, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": _TYPES[kind], "message": message}}


def from_provider_error(exc: ProviderError) -> GatewayError:
    # Never forward upstream bodies blindly: only a 400's or 404's message (it explains what's wrong
    # with the request) goes back to the client. Everything else gets a generic message.
    log.warning(
        "upstream error: provider=%s status=%s message=%s", exc.provider, exc.status, exc.message
    )
    if exc.status == 429:
        return GatewayError(429, "rate_limit", f"Provider {exc.provider} is rate limiting.")
    if exc.status == 400:
        return GatewayError(400, "invalid_request", exc.message)
    if exc.status == 404:
        # e.g. a model name the upstream doesn't know: the client's to fix, not "try again".
        return GatewayError(404, "not_found", exc.message)
    return GatewayError(502, "upstream", f"Provider {exc.provider} failed. Try again later.")


def error_body(path: str, kind: ErrorKind, message: str) -> dict[str, Any]:
    if path.startswith("/admin/"):
        return {"error": {"type": _TYPES[kind], "message": message}}  # the admin API's own shape
    if path.startswith("/v1/messages"):
        return anthropic_error_body(kind, message)
    return openai_error_body(kind, message)


def _render(request: Request, error: GatewayError) -> JSONResponse:
    return JSONResponse(
        error_body(request.url.path, error.kind, error.message),
        status_code=error.status,
        headers=error.headers,
    )


async def _audited(request: Request, error: GatewayError) -> JSONResponse:
    """Render the error, then audit it: it ends the open call, or records a refusal (ADR 0009)."""
    from agent_doorway.api.audit import audit_error  # audit imports this module

    response = _render(request, error)
    await audit_error(request, error, bytes(response.body))
    return response


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def gateway_error(request: Request, exc: GatewayError) -> Response:
        return await _audited(request, exc)

    @app.exception_handler(UnknownModel)
    async def unknown_model(request: Request, exc: UnknownModel) -> Response:
        return await _audited(request, GatewayError(404, "not_found", str(exc)))

    @app.exception_handler(ProviderError)
    async def provider_error(request: Request, exc: ProviderError) -> Response:
        return await _audited(request, from_provider_error(exc))

    @app.exception_handler(AllTargetsFailed)
    async def all_targets_failed(request: Request, exc: AllTargetsFailed) -> Response:
        if exc.last is None:
            message = f"All providers for model {exc.model!r} are temporarily unavailable."
            return await _audited(request, GatewayError(503, "upstream", message))
        return await _audited(request, from_provider_error(exc.last))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> Response:
        if not request.url.path.startswith(("/v1/", "/admin/api/")):
            return await request_validation_exception_handler(request, exc)
        # Field location and message only: the offending input is never echoed back.
        first = exc.errors()[0]
        location = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{location}: {first['msg']}" if location else str(first["msg"])
        return _render(request, GatewayError(400, "invalid_request", message))
