import pytest

from agent_doorway.policy.model import Policy, PolicyError, parse_policy

FULL = """
version: 1
models: ["mock", "claude-*"]
guardrails:
  level: strict
  disabled_rules: [injection.fake_delimiter]
pii:
  redact: true
  kinds: [card, email]
rate_limits:
  key_per_minute: 120
  tenant_per_minute: 600
teams:
  support:
    models: ["mock"]
    tools: ["orders.*"]
"""


@pytest.mark.parametrize("text", ["", "   \n", "# only a comment\n"])
def test_empty_file_is_an_error(text: str) -> None:
    # A file caught half-written by a reload must not quietly mean "allow everything".
    with pytest.raises(PolicyError) as info:
        parse_policy(text, "acme.yaml")
    assert "empty" in str(info.value)


def test_version_only_gives_defaults() -> None:
    policy = parse_policy("version: 1\n", "acme.yaml")
    assert policy == Policy()
    assert policy.models == ("*",)
    assert policy.guardrails.level == "standard"
    assert policy.pii.redact is False
    assert policy.rate_limits.key_per_minute is None
    assert policy.teams == {}


def test_full_policy_parses() -> None:
    policy = parse_policy(FULL, "acme.yaml")
    assert policy.models == ("mock", "claude-*")
    assert policy.guardrails.level == "strict"
    assert policy.guardrails.disabled_rules == ("injection.fake_delimiter",)
    assert policy.pii.redact is True
    assert policy.pii.kinds == ("card", "email")
    assert policy.rate_limits.key_per_minute == 120
    assert policy.rate_limits.tenant_per_minute == 600
    assert policy.teams["support"].models == ("mock",)
    assert policy.teams["support"].tools == ("orders.*",)


def test_unknown_key_rejected() -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy("guardrail:\n  level: strict\n", "acme.yaml")
    assert "guardrail" in str(info.value)
    assert "acme.yaml" in str(info.value)


def test_bad_level_rejected() -> None:
    with pytest.raises(PolicyError):
        parse_policy("guardrails:\n  level: paranoid\n", "acme.yaml")


def test_negative_rate_limit_rejected() -> None:
    with pytest.raises(PolicyError):
        parse_policy("rate_limits:\n  key_per_minute: -1\n", "acme.yaml")


def test_yaml_syntax_error_is_policy_error() -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy("models: [mock\n", "acme.yaml")
    assert "acme.yaml" in str(info.value)


def test_error_does_not_echo_values() -> None:
    with pytest.raises(PolicyError) as info:
        parse_policy("models: 123secret\n", "acme.yaml")
    assert "secret" not in str(info.value)
    assert "models" in str(info.value)


def test_unsafe_yaml_tag_rejected() -> None:
    with pytest.raises(PolicyError):
        parse_policy("models: !!python/object/apply:os.system ['true']\n", "acme.yaml")


def test_top_level_must_be_a_mapping() -> None:
    with pytest.raises(PolicyError):
        parse_policy("- mock\n- smart\n", "acme.yaml")


def test_unquoted_off_means_off() -> None:
    # YAML 1.1 reads a bare `off` as the boolean false; a policy author means the level "off".
    assert parse_policy("guardrails:\n  level: off\n", "acme.yaml").guardrails.level == "off"
    with pytest.raises(PolicyError):
        parse_policy("guardrails:\n  level: on\n", "acme.yaml")
