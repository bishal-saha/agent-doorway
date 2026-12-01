import pytest

from agent_doorway.policy.decide import guardrail_outcome, model_allowed, tool_allowed
from agent_doorway.policy.model import GuardrailLevel, Policy, parse_policy

TEAMS = """
models: ["mock", "smart", "claude-*"]
teams:
  support:
    models: ["mock", "claude-*"]
    tools: ["orders.*", "refunds.lookup"]
  research: {}
"""


def test_star_allows_any_model() -> None:
    policy = Policy()
    assert model_allowed(policy, "acme", "support", "anything-at-all").allowed


def test_glob_matches_family() -> None:
    policy = parse_policy('models: ["claude-*"]', "acme")
    assert model_allowed(policy, "acme", "support", "claude-sonnet-5-5").allowed
    assert not model_allowed(policy, "acme", "support", "gpt-5").allowed


def test_glob_is_case_sensitive() -> None:
    policy = parse_policy('models: ["claude-*"]', "acme")
    assert not model_allowed(policy, "acme", "support", "Claude-sonnet-5-5").allowed


def test_team_narrows_tenant() -> None:
    policy = parse_policy(TEAMS, "acme")
    assert model_allowed(policy, "acme", "support", "claude-opus-5-5").allowed
    # Allowed for the tenant, but not in the support team's own list.
    refused = model_allowed(policy, "acme", "support", "smart")
    assert not refused.allowed
    assert refused.rule == "teams.support.models"


def test_team_cannot_widen_tenant() -> None:
    policy = parse_policy('models: ["mock"]\nteams:\n  support:\n    models: ["*"]\n', "acme")
    refused = model_allowed(policy, "acme", "support", "gpt-5")
    assert not refused.allowed
    assert refused.rule == "models"


def test_team_without_models_inherits() -> None:
    policy = parse_policy(TEAMS, "acme")
    assert model_allowed(policy, "acme", "research", "smart").allowed
    assert model_allowed(policy, "acme", "unknown-team", "smart").allowed


def test_refusal_names_rule() -> None:
    policy = parse_policy('models: ["mock"]', "acme")
    refused = model_allowed(policy, "acme", "support", "gpt-5")
    assert refused.rule == "models"
    assert refused.message == "Model 'gpt-5' is not allowed for team acme/support."


def test_tool_denied_by_default() -> None:
    policy = parse_policy(TEAMS, "acme")
    refused = tool_allowed(policy, "acme", "research", "orders", "lookup")
    assert not refused.allowed
    assert refused.rule == "teams.research.tools"
    assert not tool_allowed(policy, "acme", "unknown-team", "orders", "lookup").allowed


def test_tool_glob() -> None:
    policy = parse_policy(TEAMS, "acme")
    assert tool_allowed(policy, "acme", "support", "orders", "lookup").allowed
    assert tool_allowed(policy, "acme", "support", "orders", "cancel").allowed
    assert tool_allowed(policy, "acme", "support", "refunds", "lookup").allowed
    refused = tool_allowed(policy, "acme", "support", "refunds", "issue")
    assert not refused.allowed
    assert refused.message == "Tool 'refunds.issue' is not allowed for team acme/support."


@pytest.mark.parametrize(
    ("level", "hits", "action"),
    [
        ("off", ("injection.reveal_prompt",), "allow"),
        ("standard", (), "allow"),
        ("standard", ("injection.reveal_prompt",), "flag"),
        ("strict", (), "allow"),
        ("strict", ("injection.reveal_prompt",), "block"),
    ],
)
def test_outcome_levels(level: GuardrailLevel, hits: tuple[str, ...], action: str) -> None:
    outcome = guardrail_outcome(level, hits, disabled=())
    assert outcome.action == action
    assert outcome.rules == (hits if action != "allow" else ())


def test_disabled_rules_ignored() -> None:
    hits = ("injection.fake_delimiter", "injection.reveal_prompt")
    outcome = guardrail_outcome("strict", hits, disabled=("injection.fake_delimiter",))
    assert outcome.action == "block"
    assert outcome.rules == ("injection.reveal_prompt",)
    only_disabled = guardrail_outcome("strict", hits[:1], disabled=hits[:1])
    assert only_disabled.action == "allow"
