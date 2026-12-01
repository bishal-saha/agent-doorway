"""Which addresses the gateway may connect to on a tenant's behalf.

Upstream MCP server URLs come from tenant policies, so without a rule a tenant could point one at
the cloud metadata service (169.254.169.254) or an internal admin API: server-side request
forgery. The rule is checked against every address a name resolves to, at the moment of
connecting (``egress/transport.py``), so DNS answers that change later can't sneak past.

What is allowed: IPv4 that Python calls globally routable (and not multicast or CGNAT), and IPv6
in the global unicast range 2000::/3 except the tunnelling prefixes (6to4 2002::/16, Teredo
2001::/32, NAT64 64:ff9b::/96 and 64:ff9b:1::/48) and the documentation range. Traps this avoids:
CGNAT (100.64.0.0/10) is not "private" to Python, multicast and NAT64 are "global", and the
deprecated site-local fec0::/10 is "global" too. IPv4 hidden inside IPv6 (mapped, compatible,
SIIT, 6to4, Teredo, NAT64) is unwrapped and checked against the metadata addresses, which are
never allowed, not even by an operator exception.

Exceptions are per tenant (each tenant writes its own server URLs, so one tenant's internal
server must not be reachable by another), as host names, ``host:port`` or narrow CIDRs.
"""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

import httpx2

from agent_doorway.config import Settings

IPAddress = IPv4Address | IPv6Address
IPNetwork = IPv4Network | IPv6Network

METADATA = frozenset({ip_address("169.254.169.254"), ip_address("fd00:ec2::254")})
CGNAT = ip_network("100.64.0.0/10")
GLOBAL_UNICAST = ip_network("2000::/3")
NAT64 = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))
NOT_DIRECT = (  # inside 2000::/3, but tunnels to IPv4 space or not routable
    ip_network("2002::/16"),
    ip_network("2001::/32"),
    ip_network("2001:db8::/32"),
)
COMPAT = ip_network("::/96")  # IPv4-compatible (deprecated): ::a.b.c.d
SIIT = ip_network("::ffff:0:0:0/96")  # ::ffff:0:a.b.c.d


class EgressBlocked(httpx2.ConnectError):
    """A connection the egress policy refused. The message names the host and rule, no addresses."""

    def __init__(self, host: str, rule: str) -> None:
        super().__init__(f"egress policy refused {host!r} ({rule})")
        self.host = host
        self.rule = rule


def _host(name: str) -> str:
    return name.lower().rstrip(".")


@dataclass(frozen=True)
class EgressPolicy:
    # (host, port or None for any port)
    allowed_hosts: frozenset[tuple[str, int | None]] = frozenset()
    allowed_cidrs: tuple[IPNetwork, ...] = ()

    @classmethod
    def for_tenant(cls, settings: Settings, tenant_slug: str) -> "EgressPolicy":
        """The operator's exceptions for one tenant: its own entries plus those for "*"."""
        hosts: set[tuple[str, int | None]] = set()
        for entry in [
            *settings.egress_allowed_hosts.get("*", []),
            *settings.egress_allowed_hosts.get(tenant_slug, []),
        ]:
            name, _, port = entry.rpartition(":") if ":" in entry else (entry, "", "")
            hosts.add((_host(name), int(port)) if port else (_host(entry), None))
        cidrs = [
            *settings.egress_allowed_cidrs.get("*", []),
            *settings.egress_allowed_cidrs.get(tenant_slug, []),
        ]
        return cls(frozenset(hosts), tuple(ip_network(c, strict=False) for c in cidrs))

    def allows_host(self, host: str, port: int | None) -> bool:
        name = _host(host)
        return (name, None) in self.allowed_hosts or (
            port is not None and (name, port) in self.allowed_hosts
        )


def _embedded_ipv4(ip: IPv6Address) -> IPv4Address | None:
    """An IPv4 address carried inside an IPv6 one, in any of the usual ways."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip.teredo is not None:
        return ip.teredo[1]
    if any(ip in network for network in (*NAT64, COMPAT, SIIT)):
        return IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _ipv4_allowed(ip: IPv4Address) -> bool:
    return ip.is_global and not ip.is_multicast and ip not in CGNAT


def check_address(
    host: str, ip: IPAddress, policy: EgressPolicy, port: int | None = None
) -> str | None:
    """The rule refusing a connection to ``ip`` for ``host`` (and ``port``), or None if allowed."""
    embedded = _embedded_ipv4(ip) if isinstance(ip, IPv6Address) else None
    if ip in METADATA or embedded in METADATA:
        return "egress.metadata"  # never allowed, not even by an exception
    if policy.allows_host(host, port) or any(ip in network for network in policy.allowed_cidrs):
        return None
    if isinstance(ip, IPv4Address):
        return None if _ipv4_allowed(ip) else "egress.internal"
    if ip.ipv4_mapped is not None:
        return None if _ipv4_allowed(ip.ipv4_mapped) else "egress.internal"
    direct = ip in GLOBAL_UNICAST and not any(ip in network for network in NOT_DIRECT)
    return None if direct and ip.is_global else "egress.internal"
