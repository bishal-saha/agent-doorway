"""Rate limits through the HTTP API with the production Redis defaults (needs Docker)."""

from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from testcontainers.community.redis import RedisContainer

pytestmark = pytest.mark.integration


def test_api_rate_limit_with_real_redis(
    redis: RedisContainer, make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    host, port = redis.get_container_host_ip(), redis.get_exposed_port(6379)
    client = make_client(
        redis_reliability=True,
        redis_url=f"redis://{host}:{port}/0",
        rate_limit_key_per_minute=2,
    )
    body = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}
    # `with`: one event loop for all requests (like uvicorn). Without it, TestClient starts a
    # loop per request and the pooled Redis connection from the first loop can't be reused.
    with client:
        codes = [
            client.post("/v1/chat/completions", json=body, headers=auth_headers).status_code
            for _ in range(3)
        ]
    assert codes == [200, 200, 429]
