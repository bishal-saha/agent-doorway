"""Budget decisions as a pure function: spend and prices in, allow / warn / refuse out."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from agent_doorway.metering.prices import ModelPrice
from agent_doorway.policy.model import Budget

MICROS = 1_000_000


@dataclass(frozen=True)
class BudgetDecision:
    action: Literal["allow", "warn", "refuse"]
    rule: str | None = None
    message: str = ""
    used_pct: int = 0


def budget_check(
    budget: Budget | None,
    spent_micros: int,
    chain: Sequence[tuple[str, ModelPrice | None]],
    tenant_slug: str,
    team_slug: str,
) -> BudgetDecision:
    """``chain`` is every model the request could be served by (an alias's fallbacks included).

    A team with a budget may only use priced models: an unpriced one could spend without limit.
    The check uses spend recorded before this call, so calls already in flight can overshoot the
    limit by their own cost (ADR 0008).
    """
    if budget is None:
        return BudgetDecision("allow")
    for model, price in chain:
        if price is None:
            message = f"Model {model!r} has no price, so a team with a budget can't use it."
            return BudgetDecision("refuse", "budget.unpriced", message)
    limit = int(budget.monthly_usd * MICROS)
    used_pct = spent_micros * 100 // limit
    if spent_micros >= limit:
        message = (
            f"Team {tenant_slug}/{team_slug} has used its monthly budget of "
            f"${budget.monthly_usd:.2f}."
        )
        return BudgetDecision("refuse", "budget.exceeded", message, used_pct)
    if spent_micros >= budget.warn_at * limit:
        return BudgetDecision("warn", "budget.warning", "", used_pct)
    return BudgetDecision("allow", None, "", used_pct)
