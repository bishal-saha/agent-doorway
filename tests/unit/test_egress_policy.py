"""Which addresses the gateway may connect to on behalf of a tenant (SSRF protection)."""

from ipaddress import ip_address

import pytest
from pydantic import ValidationError

from agent_doorway.config import Settings
from agent_doorway.egress.policy import EgressPolicy, check_address

NONE = EgressPolicy.from_settings(Settings(_env_file=None))  # type: ignore[call-arg]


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


def make(hosts: list[str] | None = None, cidrs: list[str] | None = None) -> EgressPolicy:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None, egress_allowed_hosts=hosts or [], egress_allowed_cidrs=cidrs or []
    )
    return EgressPolicy.from_settings(settings)


def test_metadata_denied_even_if_allowlisted() -> None:
    policy = make(hosts=["metadata.internal"], cidrs=["169.254.169.0/24"])
    meta = ip_address("169.254.169.254")
    assert check_address("metadata.internal", meta, policy) == "egress.metadata"


def test_allowed_host_and_cidr_admit_internal() -> None:
    policy = make(hosts=["kestrel-mcp"], cidrs=["10.20.30.0/28"])
    assert check_address("kestrel-mcp", ip_address("172.18.0.5"), policy) is None
    assert (
        check_address("KESTREL-MCP", ip_address("172.18.0.5"), policy) is None
    )  # DNS is case-free
    assert check_address("other", ip_address("10.20.30.7"), policy) is None
    assert check_address("other", ip_address("10.20.30.99"), policy) == "egress.internal"
    assert check_address("kestrel-mcp.evil.example", ip_address("172.18.0.5"), policy) == (
        "egress.internal"
    )


@pytest.mark.parametrize(
    "cidr", ["10.0.0.0/8", "10.0.0.0/23", "fd00::/48", "0.0.0.0/0", "not-a-cidr"]
)
def test_wide_cidr_rejected_at_startup(cidr: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, egress_allowed_cidrs=[cidr])  # type: ignore[call-arg]


def test_cidrs_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOORWAY_EGRESS_ALLOWED_CIDRS", '["10.1.2.0/28"]')
    monkeypatch.setenv("DOORWAY_EGRESS_ALLOWED_HOSTS", '["kestrel-mcp"]')
    policy = EgressPolicy.from_settings(Settings(_env_file=None))  # type: ignore[call-arg]
    assert check_address("x", ip_address("10.1.2.3"), policy) is None
    assert "kestrel-mcp" in policy.allowed_hosts
