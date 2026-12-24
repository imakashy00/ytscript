from datetime import UTC, datetime, timedelta

import pytest

from app.core.plans import FREE, PAID_PLANS, PRO, STARTER, change_kind, plan_price_ids
from app.models.user import RENEWAL_LEEWAY, Subscription
from app.services.usage import FREE_PERIOD, plan_for, usage_period

NOW = datetime.now(UTC)


def subscription(**values) -> Subscription:
    defaults = {
        "status": "active",
        "subscription_id": "sub_1",
        "price_id": "pri_pro_monthly",
        "current_period_start": NOW - timedelta(days=3),
        "current_period_end": NOW + timedelta(days=27),
    }
    return Subscription(**{**defaults, **values})


@pytest.mark.parametrize("plan", PAID_PLANS)
@pytest.mark.parametrize(("interval", "months"), [("monthly", 1), ("yearly", 12)])
def test_every_plan_keeps_a_75_percent_margin(plan, interval, months):
    """At full use, nothing cached: $0.40 proxy cost per 1,000 and Paddle's 5% + 50c."""
    price = plan.price(interval)
    costs = plan.credits * months * 0.40 / 1000 + price * 0.05 + 0.50
    assert (price - costs) / price >= 0.75


def test_price_ids_cover_every_paid_plan():
    assert len(set(plan_price_ids().values())) == 6


@pytest.mark.parametrize(
    ("current", "new", "kind"),
    [
        ("starter_monthly", "pro_monthly", "upgrade"),
        ("starter_yearly", "scale_yearly", "upgrade"),
        ("pro_monthly", "pro_yearly", "upgrade"),
        ("pro_monthly", "scale_yearly", "upgrade"),
        ("scale_monthly", "starter_monthly", "downgrade"),
        ("scale_monthly", "starter_yearly", None),
        ("pro_yearly", "pro_monthly", None),
        ("pro_yearly", "scale_monthly", None),
        ("pro_monthly", "pro_monthly", None),
        ("unknown", "pro_monthly", None),
    ],
)
def test_plan_changes(current, new, kind):
    assert change_kind(current, new) == kind


def test_which_plan_applies():
    assert plan_for(subscription()) is PRO
    assert plan_for(subscription(price_id="pri_starter_yearly")) is STARTER
    assert plan_for(subscription(price_id="pri_other")) is FREE
    assert plan_for(subscription(status="paused")) is FREE
    assert plan_for(subscription(status="canceled")) is FREE
    assert plan_for(None) is FREE
    # A new account, including one with an old 15-day trial date still set.
    free = subscription(status="trial", subscription_id=None, trial_end=NOW + timedelta(9))
    assert plan_for(free) is FREE


def test_a_late_renewal_webhook_does_not_cut_customers_off():
    ended = subscription(current_period_end=NOW - timedelta(minutes=5))
    assert plan_for(ended) is PRO
    assert plan_for(subscription(current_period_end=NOW - RENEWAL_LEEWAY)) is FREE
    canceled = subscription(
        current_period_end=NOW - timedelta(minutes=5), cancel_at=NOW - timedelta(minutes=5)
    )
    assert plan_for(canceled) is FREE


def test_yearly_plans_reset_every_month():
    start = NOW - timedelta(days=100)
    yearly = subscription(
        price_id="pri_pro_yearly",
        current_period_start=start,
        current_period_end=start + timedelta(days=365),
    )
    begins, ends = usage_period(yearly, NOW)
    assert begins <= NOW < ends and timedelta(days=28) <= ends - begins <= timedelta(days=31)


def test_months_of_different_length():
    sub = subscription(
        current_period_start=datetime(2027, 1, 31, 9, tzinfo=UTC), current_period_end=None
    )
    assert usage_period(sub, datetime(2027, 2, 28, 10, tzinfo=UTC)) == (
        datetime(2027, 2, 28, 9, tzinfo=UTC),
        datetime(2027, 3, 31, 9, tzinfo=UTC),
    )


def test_free_credits_never_reset():
    assert usage_period(None, NOW) == (FREE_PERIOD, None)
