"""The guarded transport checks the address it actually dials, not the name in the URL."""

from collections.abc import Iterable
from typing import Any

import anyio
import httpcore2
import httpx2
import pytest

from agent_doorway.egress import transport as guarded
from agent_doorway.egress.policy import EgressBlocked, EgressPolicy
from agent_doorway.egress.transport import GuardedBackend, guarded_client, guarded_transport

pytestmark = pytest.mark.anyio
POLICY = EgressPolicy()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class RecordingBackend(httpcore2.AsyncNetworkBackend):
    """Stands in for the real network: records what would be dialled, connects nowhere."""

    def __init__(self) -> None:
        self.dialled: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  # httpcore2's interface
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        self.dialled.append((host, port))
        raise httpcore2.ConnectError("test backend: not connecting")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109  # httpcore2's interface
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise NotImplementedError

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


def resolving_to(monkeypatch: pytest.MonkeyPatch, *ips: str) -> None:
    async def fake_getaddrinfo(host: str, port: int, **kwargs: Any) -> list[Any]:
        return [(None, None, None, "", (ip, port)) for ip in ips]

    monkeypatch.setattr(guarded, "getaddrinfo", fake_getaddrinfo)


async def test_any_denied_address_refuses_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # A rebinding-style answer: one public address, one internal. Nothing may be dialled.
    resolving_to(monkeypatch, "93.184.216.34", "10.0.0.5")
    inner = RecordingBackend()
    with pytest.raises(EgressBlocked) as info:
        await GuardedBackend(POLICY, inner).connect_tcp("svc.example", 443)
    assert inner.dialled == []
    assert info.value.rule == "egress.internal"
    assert "10.0.0.5" not in str(info.value)  # the host and rule only


async def test_metadata_answer_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    resolving_to(monkeypatch, "169.254.169.254")
    inner = RecordingBackend()
    with pytest.raises(EgressBlocked) as info:
        await GuardedBackend(POLICY, inner).connect_tcp("innocent.example", 80)
    assert info.value.rule == "egress.metadata"
    assert inner.dialled == []


async def test_dials_the_checked_ip_not_the_name(monkeypatch: pytest.MonkeyPatch) -> None:
    resolving_to(monkeypatch, "93.184.216.34")
    inner = RecordingBackend()
    with pytest.raises(httpcore2.ConnectError):
        await GuardedBackend(POLICY, inner).connect_tcp("svc.example", 443)
    # The name is never handed to the inner backend, so it can't be resolved a second time.
    assert inner.dialled == [("93.184.216.34", 443)]


async def test_unix_sockets_refused() -> None:
    with pytest.raises(EgressBlocked):
        await GuardedBackend(POLICY, RecordingBackend()).connect_unix_socket("/var/run/docker.sock")


async def test_unresolvable_host_is_a_connect_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(host: str, port: int, **kwargs: Any) -> list[Any]:
        raise OSError("name or service not known")

    monkeypatch.setattr(guarded, "getaddrinfo", fail)
    with pytest.raises(httpcore2.ConnectError):
        await GuardedBackend(POLICY, RecordingBackend()).connect_tcp("nowhere.invalid", 80)


async def test_redirect_not_followed() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": "http://169.254.169.254/latest"})

    client = guarded_client(POLICY, timeout=5.0)
    assert client.follow_redirects is False
    test_client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), follow_redirects=client.follow_redirects
    )
    response = await test_client.get("https://upstream.example/mcp")
    assert response.status_code == 302  # handed back as is, never followed
    await client.aclose()


async def test_transport_uses_guarded_backend() -> None:
    # Pins the one private detail this relies on: the transport's connection pool.
    transport = guarded_transport(POLICY)
    pool = transport._pool
    assert isinstance(pool, httpcore2.AsyncConnectionPool)
    assert isinstance(pool._network_backend, GuardedBackend)
    await transport.aclose()


async def test_blocked_connection_surfaces_as_egress_error_through_httpx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolving_to(monkeypatch, "127.0.0.1")
    client = guarded_client(POLICY, timeout=5.0)
    with pytest.raises(httpx2.ConnectError) as info:
        await client.get("http://localhost-alias.example:8080/mcp")
    assert "egress" in str(info.value)
    await client.aclose()


async def test_one_tenant_filling_its_pool_does_not_block_another() -> None:
    """Each tenant has its own client and pool: a hanging upstream only uses up its own tenant's
    connections, and waiting for one is bounded by the pool timeout."""
    import time

    from agent_doorway.config import Settings as S

    async def hang(stream: Any) -> None:
        await anyio.sleep(30)

    async def answer(stream: Any) -> None:
        await stream.receive()
        await stream.send(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    settings = S(  # type: ignore[call-arg]
        _env_file=None, egress_allowed_cidrs={"*": ["127.0.0.0/24"]}
    )
    async with (
        await anyio.create_tcp_listener(local_host="127.0.0.1") as hanging,
        await anyio.create_tcp_listener(local_host="127.0.0.1") as healthy,
        anyio.create_task_group() as servers,
    ):
        servers.start_soon(hanging.serve, hang)
        servers.start_soon(healthy.serve, answer)
        hang_port = hanging.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610  # anyio, not Django
        ok_port = healthy.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610  # anyio, not Django
        tenant_a = guarded_client(
            EgressPolicy.for_tenant(settings, "a"), timeout=3.0, max_connections=2, pool_timeout=0.5
        )
        tenant_b = guarded_client(
            EgressPolicy.for_tenant(settings, "b"), timeout=3.0, max_connections=2, pool_timeout=0.5
        )
        outcomes: list[str] = []

        async def stuck() -> None:
            try:
                await tenant_a.get(f"http://127.0.0.1:{hang_port}/")
            except httpx2.PoolTimeout:
                outcomes.append("pool timeout")
            except httpx2.TimeoutException:
                outcomes.append("read timeout")

        async with anyio.create_task_group() as clients:
            for _ in range(3):
                clients.start_soon(stuck)
            await anyio.sleep(0.2)
            started = time.perf_counter()
            response = await tenant_b.get(f"http://127.0.0.1:{ok_port}/")
            elapsed = time.perf_counter() - started
        assert response.status_code == 200
        assert elapsed < 0.5  # served at once, while tenant a's pool was full
        assert (
            "pool timeout" in outcomes
        )  # the third of tenant a's calls waited 0.5 s, not for ever
        await tenant_a.aclose()
        await tenant_b.aclose()
        servers.cancel_scope.cancel()


async def test_tenant_clients_are_separate_and_cached() -> None:
    from agent_doorway.config import Settings as S
    from agent_doorway.egress.transport import TenantClients

    settings = S(_env_file=None, egress_allowed_hosts={"kestrel": ["kestrel-mcp"]})  # type: ignore[call-arg]
    clients = TenantClients(settings, timeout=5.0)
    kestrel, again, globex = clients.get("kestrel"), clients.get("kestrel"), clients.get("globex")
    assert kestrel is again and kestrel is not globex
    backend = lambda client: client._transport._pool._network_backend  # noqa: E731
    assert backend(kestrel)._policy.allows_host("kestrel-mcp", 8000)
    assert not backend(globex)._policy.allows_host("kestrel-mcp", 8000)
    await clients.aclose()
    assert kestrel.is_closed and globex.is_closed
