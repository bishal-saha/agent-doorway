"""Contract tests: the official SDKs, unchanged, talking to the gateway in-process.

The SDKs get an httpx2 client whose transport calls the ASGI app directly, so these run as fast as
unit tests, with no server, no network and no provider key.
"""

from collections.abc import Callable

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def app(make_client: Callable[..., TestClient]) -> FastAPI:
    application = make_client().app
    assert isinstance(application, FastAPI)
    return application


@pytest.fixture
def http_client(app: FastAPI) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
