"""Budget decisions, as a pure function."""

from decimal import Decimal

from agent_doorway.metering.budget import budget_check
from agent_doorway.metering.prices import ModelPrice
from agent_doorway.policy.model import Budget, parse_policy

PRICE = ModelPrice(
    input_per_mtok=Decimal(1), output_per_mtok=Decimal(1), source="x", retrieved="2026-12-01"
)
BUDGET = Budget(monthly_usd=Decimal("0.10"))  # 100_000 micro-dollars, warn at 80 %
PRICED = [("mock", PRICE)]


def test_no_budget_always_allows() -> None:
    assert budget_check(None, 10**12, [("gpt-x", None)], "acme", "support").action == "allow"


def test_under_soft_allows() -> None:
    assert budget_check(BUDGET, 79_999, PRICED, "acme", "support").action == "allow"


def test_soft_warns_with_pct() -> None:
    decision = budget_check(BUDGET, 85_000, PRICED, "acme", "support")
    assert (decision.action, decision.used_pct) == ("warn", 85)


def test_at_limit_refuses() -> None:
    decision = budget_check(BUDGET, 100_000, PRICED, "acme", "support")
    assert decision.action == "refuse"
    assert decision.rule == "budget.exceeded"
    assert decision.message == "Team acme/support has used its monthly budget of $0.10."


def test_alias_with_unpriced_target_refused() -> None:
    chain = [("mock", PRICE), ("gpt-x", None)]
    decision = budget_check(BUDGET, 0, chain, "acme", "support")
    assert decision.action == "refuse"
    assert decision.rule == "budget.unpriced"
    assert decision.message == "Model 'gpt-x' has no price, so a team with a budget can't use it."


def test_budget_in_policy_yaml() -> None:
    policy = parse_policy(
        "teams:\n  support:\n    budget:\n      monthly_usd: 25.50\n      warn_at: 0.9\n",
        "acme.yaml",
    )
    budget = policy.teams["support"].budget
    assert budget is not None
    assert (budget.monthly_usd, budget.warn_at) == (Decimal("25.50"), Decimal("0.9"))


def test_bad_budgets_refused() -> None:
    import pytest

    from agent_doorway.policy.model import PolicyError

    # 0.0000001 is above zero but below one micro-dollar: it would make the limit 0 (a 500 on
    # every call), so it is refused when the policy loads.
    bad_budgets = [
        "monthly_usd: 0",
        "monthly_usd: -1",
        "monthly_usd: 0.0000001",
        "monthly_usd: 5\n      warn_at: 1.5",
    ]
    for bad in bad_budgets:
        with pytest.raises(PolicyError):
            parse_policy(f"teams:\n  support:\n    budget:\n      {bad}\n", "acme.yaml")


# ---- the budget gate in the API ---------------------------------------------------------------

import uuid  # noqa: E402
from collections.abc import Callable  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from agent_doorway.auth.principal import Principal  # noqa: E402
from agent_doorway.providers.mock import MockProvider  # noqa: E402
from agent_doorway.providers.router import ProviderRouter  # noqa: E402

CHAT, MESSAGES = "/v1/chat/completions", "/v1/messages"
# One mock call ("where is my order": 4 in, 7 out) costs 18,000 micro-dollars at the demo prices,
# so a $0.05 budget warning at 50 %: calls 1-2 pass, call 3 warns (72 %), call 4 is refused.
BUDGETED = (
    "teams:\n  support:\n    budget:\n      monthly_usd: 0.05\n      warn_at: 0.5\n  finance: {}\n"
)


def ask(client: TestClient, path: str, headers: dict[str, str], model: str = "mock") -> Any:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "where is my order"}],
    }
    if path == MESSAGES:
        body["max_tokens"] = 50
    return client.post(path, json=body, headers=headers)


@pytest.mark.parametrize("path", [CHAT, MESSAGES])
def test_team_hits_budget_warn_then_402_both_shapes(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], path: str
) -> None:
    client = make_client(policies={"acme": BUDGETED})
    first, second, third = (ask(client, path, auth_headers) for _ in range(3))
    assert first.status_code == second.status_code == third.status_code == 200
    assert "x-doorway-budget" not in second.headers
    assert third.headers["x-doorway-budget"] == "warning; used=72%"
    refused = ask(client, path, auth_headers)
    assert refused.status_code == 402
    assert refused.headers["x-doorway-rules"] == "budget.exceeded"
    message = "Team acme/support has used its monthly budget of $0.05."
    if path == CHAT:
        assert refused.json()["error"] == {
            "message": message,
            "type": "budget_exceeded_error",
            "param": None,
            "code": None,
        }
    else:
        assert refused.json() == {
            "type": "error",
            "error": {"type": "budget_exceeded_error", "message": message},
        }
    assert len(client.app.state.usage.events) == 3  # type: ignore[attr-defined]  # refused: not made


def test_streamed_spend_counts_toward_budget(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(policies={"acme": BUDGETED})
    body = {
        "model": "mock",
        "stream": True,
        "messages": [{"role": "user", "content": "where is my order"}],
    }
    for _ in range(3):
        assert client.post(CHAT, json=body, headers=auth_headers).status_code == 200
    assert ask(client, CHAT, auth_headers).status_code == 402


def test_other_team_unaffected(
    make_client: Callable[..., TestClient],
    auth_headers: dict[str, str],
    test_principal: Principal,
) -> None:
    support_key = auth_headers["Authorization"].removeprefix("Bearer ")
    finance_key = "dw_finance_" + "f" * 32
    finance = Principal(
        tenant_id=test_principal.tenant_id,
        tenant_slug="acme",
        team_id=uuid.uuid4(),
        team_slug="finance",
        key_id=uuid.uuid4(),
        key_prefix="dw_finance_",
    )
    client = make_client(
        policies={"acme": BUDGETED}, keys={support_key: test_principal, finance_key: finance}
    )
    for _ in range(4):
        ask(client, CHAT, auth_headers)
    assert ask(client, CHAT, auth_headers).status_code == 402
    response = ask(client, CHAT, {"Authorization": f"Bearer {finance_key}"})
    assert response.status_code == 200 and "x-doorway-budget" not in response.headers


def test_budgeted_team_unpriced_model_402(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], tmp_path: Path
) -> None:
    prices = tmp_path / "prices.yaml"
    prices.write_text('version: "empty"\nmodels: {}\n')
    client = make_client(policies={"acme": BUDGETED}, prices_file=prices)
    response = ask(client, CHAT, auth_headers)
    assert response.status_code == 402
    assert response.headers["x-doorway-rules"] == "budget.unpriced"
    assert client.app.state.usage.events == []  # type: ignore[attr-defined]


def test_alias_chain_checked_for_prices(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], tmp_path: Path
) -> None:
    prices = tmp_path / "prices.yaml"
    prices.write_text(
        'version: "v"\nmodels:\n  mock:\n    input_per_mtok: 1\n    output_per_mtok: 1\n'
        '    source: "demo price, not a real price"\n    retrieved: 2026-12-01\n'
    )
    router = ProviderRouter({"mock": MockProvider()}, routes={"smart": ["mock", "mock-slow"]})
    client = make_client(router, policies={"acme": BUDGETED}, prices_file=prices)
    response = ask(client, CHAT, auth_headers, model="smart")
    assert response.status_code == 402
    assert "'mock-slow' has no price" in response.json()["error"]["message"]


# ---- streams cut short are charged the worst case (owner decision 2026-12-01) ------------------


@pytest.mark.parametrize(("path", "max_tokens"), [(CHAT, 1024), (MESSAGES, 50)])
def test_budgeted_stream_cut_short_charged_worst_case(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], path: str, max_tokens: int
) -> None:
    # A stream that ends early has no usage from the provider. For a team with a budget it is
    # charged the input tokens the provider reported at the start plus the max_tokens the gateway
    # sent (OpenAI shape default 1024), so abandoning streams can't get past the budget.
    client = make_client(policies={"acme": BUDGETED})
    body: dict[str, Any] = {
        "model": "mock-cut",
        "stream": True,
        "messages": [{"role": "user", "content": "where is my order"}],
    }
    if path == MESSAGES:
        body["max_tokens"] = max_tokens
    client.post(path, json=body, headers=auth_headers)
    [recorded] = client.app.state.usage.events  # type: ignore[attr-defined]
    assert recorded.status == "incomplete"
    assert (recorded.input_tokens, recorded.output_tokens) == (4, None)
    assert recorded.cost_micros == 4 * 1000 + max_tokens * 2000  # demo prices per MTok
    assert ask(client, path, auth_headers).status_code == 402  # worst case is over $0.05


def test_unbudgeted_stream_cut_short_still_uncharged(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(policies={"acme": "teams:\n  support: {}\n"})
    body = {"model": "mock-cut", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
    client.post(CHAT, json=body, headers=auth_headers)
    [recorded] = client.app.state.usage.events  # type: ignore[attr-defined]
    assert recorded.cost_micros is None
