"""Which addresses the gateway may connect to on behalf of a tenant (SSRF protection)."""

from ipaddress import ip_address

import pytest
from pydantic import ValidationError

from agent_doorway.config import Settings
from agent_doorway.egress.policy import EgressPolicy, check_address

NONE = EgressPolicy()  # no exceptions at all


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "::1",
        "10.1.2.3",
        "172.16.5.4",
        "192.168.0.10",
        "fc00::1",
        "fd12:3456::1",
        "fe80::1",
        "169.254.10.10",
        "100.64.0.1",  # CGNAT: is_private says False, so it needs its own rule
        "0.0.0.0",  # noqa: S104  # an address to refuse, not to bind
        "::",
        "224.0.0.1",  # multicast: is_global says True
        "255.255.255.255",
        "::ffff:10.0.0.1",
    ],
)
def test_internal_addresses_denied(ip: str) -> None:
    assert check_address("svc.example", ip_address(ip), NONE) == "egress.internal"


@pytest.mark.parametrize("ip", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"])
def test_public_addresses_allowed(ip: str) -> None:
    assert check_address("svc.example", ip_address(ip), NONE) is None


@pytest.mark.parametrize(
    "ip",
    [
        "169.254.169.254",
        "fd00:ec2::254",
        "::ffff:169.254.169.254",  # IPv4-mapped IPv6
        "64:ff9b::a9fe:a9fe",  # NAT64: is_global says True
        "64:ff9b:1::a9fe:a9fe",
    ],
)
def test_mapped_and_nat64_metadata_denied(ip: str) -> None:
    assert check_address("svc.example", ip_address(ip), NONE) == "egress.metadata"


def test_other_nat64_addresses_denied_as_internal() -> None:
    assert check_address("svc.example", ip_address("64:ff9b::a00:1"), NONE) == "egress.internal"


def make(
    hosts: dict[str, list[str]] | None = None,
    cidrs: dict[str, list[str]] | None = None,
    tenant: str = "acme",
) -> EgressPolicy:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, egress_allowed_hosts=hosts or {}, egress_allowed_cidrs=cidrs or {}
    )
    return EgressPolicy.for_tenant(settings, tenant)


def test_metadata_denied_even_if_allowlisted() -> None:
    policy = make(hosts={"acme": ["metadata.internal"]}, cidrs={"acme": ["169.254.169.0/24"]})
    meta = ip_address("169.254.169.254")
    assert check_address("metadata.internal", meta, policy) == "egress.metadata"


def test_allowed_host_and_cidr_admit_internal() -> None:
    policy = make(hosts={"acme": ["kestrel-mcp"]}, cidrs={"acme": ["10.20.30.0/28"]})
    assert check_address("kestrel-mcp", ip_address("172.18.0.5"), policy) is None
    assert check_address("KESTREL-MCP.", ip_address("172.18.0.5"), policy) is None  # DNS case/dot
    assert check_address("other", ip_address("10.20.30.7"), policy) is None
    assert check_address("other", ip_address("10.20.30.99"), policy) == "egress.internal"
    assert check_address("kestrel-mcp.evil.example", ip_address("172.18.0.5"), policy) == (
        "egress.internal"
    )


def test_allowlist_is_per_tenant() -> None:
    # One tenant's internal server is not every tenant's: tenants write their own server URLs.
    hosts = {"kestrel": ["kestrel-mcp"], "*": ["shared-tools"]}
    internal = ip_address("172.18.0.5")
    assert check_address("kestrel-mcp", internal, make(hosts=hosts, tenant="kestrel")) is None
    assert check_address("kestrel-mcp", internal, make(hosts=hosts, tenant="globex")) == (
        "egress.internal"
    )
    assert check_address("shared-tools", internal, make(hosts=hosts, tenant="globex")) is None


def test_host_port_entries_admit_only_that_port() -> None:
    policy = make(hosts={"acme": ["kestrel-mcp:8000"]})
    internal = ip_address("172.18.0.5")
    assert check_address("kestrel-mcp", internal, policy, port=8000) is None
    assert check_address("kestrel-mcp", internal, policy, port=5432) == "egress.internal"
    assert check_address("kestrel-mcp", internal, policy) == "egress.internal"


@pytest.mark.parametrize(
    "ip",
    [
        "::7f00:1",  # IPv4-compatible 127.0.0.1
        "::ffff:0:a00:1",  # SIIT 10.0.0.1
        "fec0::1",  # deprecated site-local (Python calls it global)
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
        "2001::1",  # Teredo
        "2001:db8::1",  # documentation
    ],
)
def test_ipv6_outside_global_unicast_or_tunnelled_denied(ip: str) -> None:
    assert check_address("svc.example", ip_address(ip), NONE) is not None


@pytest.mark.parametrize(
    "ip",
    [
        "::a9fe:a9fe",
        "::ffff:0:a9fe:a9fe",
        "2002:a9fe:a9fe::1",
        "2001:0:4136:e378:8000:63bf:5601:5601",
    ],
)
def test_tunnelled_metadata_denied_even_if_allowlisted(ip: str) -> None:
    policy = make(hosts={"acme": ["svc.example"]})
    # Teredo stores the client IPv4 inverted: ~0x56015601 is 169.254.169.254... checked below.
    assert check_address("svc.example", ip_address(ip), policy) == "egress.metadata"


@pytest.mark.parametrize(
    "cidr", ["10.0.0.0/8", "10.0.0.0/23", "fd00::/48", "0.0.0.0/0", "not-a-cidr"]
)
def test_wide_cidr_rejected_at_startup(cidr: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, egress_allowed_cidrs={"acme": [cidr]})  # type: ignore[call-arg]


@pytest.mark.parametrize("tenant", ["Acme", "../x", ""])
def test_bad_tenant_key_rejected_at_startup(tenant: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, egress_allowed_hosts={tenant: ["x"]})  # type: ignore[call-arg]


def test_allowlists_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_EGRESS_ALLOWED_CIDRS", '{"acme": ["10.1.2.0/28"]}')
    monkeypatch.setenv("DOORWAY_EGRESS_ALLOWED_HOSTS", '{"acme": ["kestrel-mcp:8000"]}')
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    policy = EgressPolicy.for_tenant(settings, "acme")
    assert check_address("x", ip_address("10.1.2.3"), policy) is None
    assert check_address("kestrel-mcp", ip_address("10.9.9.9"), policy, port=8000) is None
