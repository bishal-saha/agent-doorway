"""An HTTP client that checks the address it actually connects to.

Checking a URL's host name when a policy is saved is not enough: the name can resolve to a public
address then, and to 169.254.169.254 a minute later (DNS rebinding). So the check sits where the
socket is opened. ``GuardedBackend`` resolves the name itself, refuses if *any* answer is
forbidden, and dials the address it checked, never the name, so nothing can resolve it a second
time. TLS still verifies the certificate against the host name, because httpcore2 starts TLS with
the URL's host after ``connect_tcp`` returns.

Redirects are not followed (a public server could answer "302 -> http://10.0.0.5/"), and a custom
transport also switches off proxy environment variables, which could route around the check.
"""

from collections.abc import Iterable
from ipaddress import ip_address
from typing import Any

import httpcore2
import httpx2
from anyio import getaddrinfo
from httpcore2._backends.anyio import AnyIOBackend

from agent_doorway.config import Settings
from agent_doorway.egress.policy import EgressBlocked, EgressPolicy, check_address


class GuardedBackend(httpcore2.AsyncNetworkBackend):
    def __init__(
        self, policy: EgressPolicy, inner: httpcore2.AsyncNetworkBackend | None = None
    ) -> None:
        self._policy = policy
        self._inner = inner or AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  # httpcore2's interface
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        try:
            answers = await getaddrinfo(host, port)
        except OSError as exc:
            raise httpcore2.ConnectError(f"could not resolve {host!r}") from exc
        addresses = [ip_address(str(answer[4][0]).split("%")[0]) for answer in answers]
        if not addresses:
            raise httpcore2.ConnectError(f"could not resolve {host!r}")
        for address in addresses:
            if (rule := check_address(host, address, self._policy, port)) is not None:
                raise EgressBlocked(host, rule)
        return await self._inner.connect_tcp(
            str(addresses[0]),
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109  # httpcore2's interface
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        raise EgressBlocked(path, "egress.unix_socket")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _GuardedTransport(httpx2.AsyncHTTPTransport):
    def __init__(self, policy: EgressPolicy, max_connections: int) -> None:
        super().__init__()
        # httpx2 has no network-backend parameter, so the pool is rebuilt with one. The pool is a
        # private attribute: test_transport_uses_guarded_backend pins this if httpx2 changes.
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=httpx2.create_ssl_context(),
            max_connections=max_connections,
            max_keepalive_connections=max(1, max_connections // 2),
            keepalive_expiry=5.0,
            network_backend=GuardedBackend(policy),
        )


def guarded_transport(policy: EgressPolicy, max_connections: int = 20) -> httpx2.AsyncHTTPTransport:
    return _GuardedTransport(policy, max_connections)


def guarded_client(
    policy: EgressPolicy,
    timeout: float,
    max_connections: int = 20,
    pool_timeout: float = 5.0,
) -> httpx2.AsyncClient:
    """One per tenant: a tenant's hanging upstream can use up only its own connections, and a
    request waiting for one gives up after ``pool_timeout`` instead of waiting for ever."""
    return httpx2.AsyncClient(
        transport=guarded_transport(policy, max_connections),
        follow_redirects=False,
        timeout=httpx2.Timeout(timeout, pool=pool_timeout),
    )


class TenantClients:
    """One guarded client per tenant, made on first use and closed together at shutdown.

    Separate clients matter twice: a pooled connection is reused without a new connect (so a pool
    shared by tenants would skip the second tenant's egress check), and each tenant's pool limits
    bound only its own traffic.
    """

    def __init__(self, settings: Settings, timeout: float) -> None:
        self._settings = settings
        self._timeout = timeout
        self._clients: dict[str, httpx2.AsyncClient] = {}

    def get(self, tenant_slug: str) -> httpx2.AsyncClient:
        client = self._clients.get(tenant_slug)
        if client is None:
            policy = EgressPolicy.for_tenant(self._settings, tenant_slug)
            client = self._clients[tenant_slug] = guarded_client(policy, self._timeout)
        return client

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
        self._clients.clear()
