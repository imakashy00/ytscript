"""The plans customers can buy: credits, limits, display prices, Paddle prices.

This is the only place to change what a plan includes. Prices here are display
only; Paddle charges whatever the configured price IDs say, so keep them equal.
See plan.md for the margin calculation behind these numbers.
"""

from dataclasses import dataclass
from typing import Literal

from app.core.settings import settings

Interval = Literal["monthly", "yearly"]
INTERVALS: tuple[Interval, ...] = ("monthly", "yearly")


@dataclass(frozen=True, slots=True)
class Plan:
    key: str
    name: str
    credits: int  # per month; Free gets them once
    per_minute: int  # API requests per minute, per account
    failed_per_hour: int  # failed lookups are free but still cost us proxy data
    monthly_price: int = 0  # USD
    yearly_price: int = 0

    def price(self, interval: str) -> int:
        return self.yearly_price if interval == "yearly" else self.monthly_price


FREE = Plan("free", "Free", credits=100, per_minute=10, failed_per_hour=20)
STARTER = Plan("starter", "Starter", 3_000, 60, 200, monthly_price=10, yearly_price=100)
PRO = Plan("pro", "Pro", 10_000, 120, 200, monthly_price=29, yearly_price=290)
SCALE = Plan("scale", "Scale", 30_000, 300, 200, monthly_price=79, yearly_price=790)

PAID_PLANS: tuple[Plan, ...] = (STARTER, PRO, SCALE)
PLANS: dict[str, Plan] = {plan.key: plan for plan in (FREE, *PAID_PLANS)}


def plan_price_ids() -> dict[str, str]:
    """Paddle price IDs keyed by "<plan>_<interval>", e.g. "pro_yearly"."""
    return {
        f"{plan.key}_{interval}": getattr(
            settings, f"PADDLE_PRICE_ID_{plan.key.upper()}_{interval.upper()}"
        )
        for plan in PAID_PLANS
        for interval in INTERVALS
    }


def plan_from_price_id(price_id: str | None) -> str:
    """The "<plan>_<interval>" ID behind a Paddle price, or "unknown"."""
    return next(
        (
            plan_id
            for plan_id, configured in plan_price_ids().items()
            if price_id and configured == price_id
        ),
        "unknown",
    )


def split_plan_id(plan_id: str) -> tuple[Plan, str] | None:
    """"pro_yearly" -> (PRO, "yearly"); None when it is not a paid plan."""
    key, _, interval = plan_id.partition("_")
    plan = PLANS.get(key)
    if plan is None or plan is FREE or interval not in INTERVALS:
        return None
    return plan, interval


def change_kind(current_id: str, new_id: str) -> str | None:
    """How a subscriber may move between plans: "upgrade", "downgrade" or None.

    Not allowed (None): the same plan, yearly to monthly, and a smaller plan on
    a different interval. Those customers cancel and buy again instead.
    """
    current, new = split_plan_id(current_id), split_plan_id(new_id)
    if current is None or new is None or current == new:
        return None
    (old_plan, old_interval), (new_plan, new_interval) = current, new
    if old_interval == new_interval:
        return "upgrade" if new_plan.credits > old_plan.credits else "downgrade"
    if new_interval == "yearly" and new_plan.credits >= old_plan.credits:
        return "upgrade"
    return None
