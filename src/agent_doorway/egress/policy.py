"""Which addresses the gateway may connect to on a tenant's behalf.

Upstream MCP server URLs come from tenant policies, so without a rule a tenant could point one at
the cloud metadata service (169.254.169.254) or an internal admin API: server-side request
forgery. The rule is checked against every address a name resolves to, at the moment of
connecting (``egress/transport.py``), so DNS answers that change later can't sneak past.

Traps that ``ipaddress.is_private`` alone would miss: CGNAT (100.64.0.0/10) is not "private",
multicast is "global", and the NAT64 form of the metadata address (64:ff9b::a9fe:a9fe) is
"global" too. IPv4-mapped IPv6 (::ffff:10.0.0.1) is unwrapped first.
"""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network

import httpx2

from agent_doorway.config import Settings

IPAddress = IPv4Address | IPv6Address
IPNetwork = IPv4Network | IPv6Network

METADATA = frozenset({ip_address("169.254.169.254"), ip_address("fd00:ec2::254")})
CGNAT = ip_network("100.64.0.0/10")
NAT64 = (ip_network("64:ff9b::/96"), ip_network("64:ff9b:1::/48"))


class EgressBlocked(httpx2.ConnectError):
    """A connection the egress policy refused. The message names the host and rule, no addresses."""

    def __init__(self, host: str, rule: str) -> None:
        super().__init__(f"egress policy refused {host!r} ({rule})")
        self.host = host
        self.rule = rule


@dataclass(frozen=True)
class EgressPolicy:
    allowed_hosts: frozenset[str] = frozenset()
    allowed_cidrs: tuple[IPNetwork, ...] = ()

    @classmethod
    def from_settings(cls, settings: Settings) -> "EgressPolicy":
        return cls(
            allowed_hosts=frozenset(h.lower().rstrip(".") for h in settings.egress_allowed_hosts),
            allowed_cidrs=tuple(ip_network(c, strict=False) for c in settings.egress_allowed_cidrs),
        )


def _embedded_ipv4(ip: IPAddress) -> IPv4Address | None:
    """The IPv4 address inside an IPv4-mapped or NAT64 IPv6 address, if there is one."""
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if any(ip in network for network in NAT64):
            return IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def check_address(host: str, ip: IPAddress, policy: EgressPolicy) -> str | None:
    """The rule that refuses connecting to ``ip`` for ``host``, or None if it is allowed."""
    embedded = _embedded_ipv4(ip)
    if ip in METADATA or embedded in METADATA:
        return "egress.metadata"  # never allowed, not even by the allowlist
    if host.lower().rstrip(".") in policy.allowed_hosts:
        return None
    if any(ip in network for network in policy.allowed_cidrs):
        return None
    target: IPAddress = ip
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped is not None:
            target = ip.ipv4_mapped  # judge ::ffff:10.0.0.1 as 10.0.0.1
        elif any(ip in network for network in NAT64):
            return "egress.internal"  # NAT64 reaches IPv4 space through a gateway: never "public"
    if not target.is_global or target.is_multicast or target in CGNAT:
        return "egress.internal"
    return None
