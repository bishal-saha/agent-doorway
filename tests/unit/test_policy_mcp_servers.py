"""Upstream MCP servers registered in a tenant's policy file."""

import pytest

from agent_doorway.policy.model import PolicyError, parse_policy


def servers(entries: str) -> str:
    return f"mcp_servers:\n{entries}"


def test_servers_parse_with_default_timeout() -> None:
    policy = parse_policy(
        servers(
            "  orders:\n    url: http://kestrel-mcp:8000/orders/mcp\n"
            "  refunds:\n    url: https://refunds.example/mcp\n    timeout_seconds: 2.5\n"
        ),
        "acme.yaml",
    )
    assert policy.mcp_servers["orders"].url == "http://kestrel-mcp:8000/orders/mcp"
    assert policy.mcp_servers["orders"].timeout_seconds == 10
    assert policy.mcp_servers["refunds"].timeout_seconds == 2.5


def test_no_servers_by_default() -> None:
    assert parse_policy("version: 1\n", "acme.yaml").mcp_servers == {}


@pytest.mark.parametrize(
    "url",
    [
        "ftp://files.example/mcp",
        "file:///etc/passwd",
        "http://user:secret@svc.example/mcp",
        "https://svc.example/mcp#frag",
        "not a url",
        "http:///mcp",
    ],
)
def test_bad_scheme_userinfo_fragment_rejected(url: str) -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy(servers(f"  orders:\n    url: '{url}'\n"), "acme.yaml")
    assert "mcp_servers.orders.url" in str(info.value)
    assert "secret" not in str(info.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data",
        "http://[fd00:ec2::254]/",
        "http://[::ffff:169.254.169.254]/",
    ],
)
def test_metadata_ip_rejected(url: str) -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy(servers(f"  orders:\n    url: '{url}'\n"), "acme.yaml")
    assert "metadata" in str(info.value)
    assert "169.254" not in str(info.value)  # the place and reason, never the value


def test_literal_internal_ip_left_to_connect_time() -> None:
    # The operator's egress allowlist lives in settings, not in the policy, so only connecting
    # can decide whether 10.20.30.5 is allowed. Metadata addresses are never allowed, so those
    # are refused right away (above).
    policy = parse_policy(servers("  orders:\n    url: http://10.20.30.5:8000/mcp\n"), "acme.yaml")
    assert policy.mcp_servers["orders"].url == "http://10.20.30.5:8000/mcp"


@pytest.mark.parametrize("name", ["Orders", "-orders", "orders_v2", "a" * 40, "or.ders"])
def test_bad_server_name_rejected(name: str) -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy(servers(f"  '{name}':\n    url: http://svc.example/mcp\n"), "acme.yaml")
    assert "mcp_servers" in str(info.value)


@pytest.mark.parametrize("timeout", ["0", "-1", "61"])
def test_timeout_bounds(timeout: str) -> None:
    with pytest.raises(PolicyError):
        parse_policy(
            servers(
                f"  orders:\n    url: http://svc.example/mcp\n    timeout_seconds: {timeout}\n"
            ),
            "acme.yaml",
        )


def test_unknown_server_key_rejected() -> None:
    with pytest.raises(PolicyError):
        parse_policy(
            servers("  orders:\n    url: http://svc.example/mcp\n    headers: {}\n"), "acme.yaml"
        )
