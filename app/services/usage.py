"""Transcript credits: how many an account has, and spending them.

`usage_counters` holds one row per account and period and is what limits
spending. `usage_records` is the log behind it, one row per charged transcript.

Paid credits reset every month, counted from the billing date (yearly plans
reset monthly too). Free credits are given once and never reset. An account
whose paid plan is paused, canceled or unpaid falls back to its Free credits.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from loguru import logger as log
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, func, select, update
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.errors import ApiError
from app.core.plans import FREE, Plan, plan_from_price_id, split_plan_id
from app.models.user import UUID_PRIMARY_KEY, Subscription

# Free credits never reset, so they all count against one fixed period.
FREE_PERIOD = datetime(2000, 1, 1, tzinfo=UTC)


class UsageCounter(Base):
    __tablename__ = "usage_counters"

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    period_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Replaces the plan's credits for this period only (set by a mid-month upgrade).
    credit_limit: Mapped[int | None] = mapped_column(Integer)


class UsageRecord(Base):
    __tablename__ = "usage_records"
    __table_args__ = (Index("ix_usage_records_user_created", "user_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Null when the transcript came from the dashboard form.
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("api_keys.id", ondelete="SET NULL")
    )
    video_id: Mapped[str] = mapped_column(String(11), nullable=False)
    language: Mapped[str] = mapped_column(String(64), nullable=False)
    cached: Mapped[bool] = mapped_column(Boolean, nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


@dataclass(frozen=True, slots=True)
class Usage:
    plan: Plan
    used: int
    limit: int
    resets_at: datetime | None  # None = never (Free)

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)


def out_of_credits(usage: Usage) -> ApiError:
    when = (
        f"They reset on {usage.resets_at:%b %d, %Y}."
        if usage.resets_at
        else "Choose a paid plan to continue."
    )
    return ApiError(
        402,
        "OUT_OF_CREDITS",
        f"You have used all {usage.limit:,} credits of your {usage.plan.name} plan. {when}",
    )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    # Clamp the day (e.g. Jan 31 + 1 month -> Feb 28/29).
    for day in (value.day, 30, 29, 28):
        try:
            return value.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    raise ValueError("unreachable")


def plan_for(subscription: Subscription | None) -> Plan:
    if subscription is None or not subscription.has_access:
        return FREE
    paid = split_plan_id(plan_from_price_id(subscription.price_id))
    if paid is None:
        log.error("Paid subscription {} has an unknown price", subscription.subscription_id)
        return FREE
    return paid[0]


def usage_period(
    subscription: Subscription | None, now: datetime
) -> tuple[datetime, datetime | None]:
    """The [start, end) window credits count against right now."""
    if plan_for(subscription) is FREE:
        return FREE_PERIOD, None
    assert subscription is not None
    now = _utc(now)
    anchor = min(now, _utc(subscription.current_period_start or subscription.created_at))
    months = (now.year - anchor.year) * 12 + (now.month - anchor.month)
    if _add_months(anchor, months) > now:
        months -= 1
    return _add_months(anchor, months), _add_months(anchor, months + 1)


async def get_usage(
    db: AsyncSession, user_id: uuid.UUID, subscription: Subscription | None
) -> Usage:
    plan = plan_for(subscription)
    start, end = usage_period(subscription, datetime.now(UTC))
    row = (
        await db.execute(
            select(UsageCounter.used, UsageCounter.credit_limit).where(
                UsageCounter.user_id == user_id, UsageCounter.period_start == start
            )
        )
    ).first()
    used, limit = row if row else (0, None)
    return Usage(plan, used, plan.credits if limit is None else limit, end)


async def charge(
    db: AsyncSession,
    user_id: uuid.UUID,
    subscription: Subscription | None,
    *,
    video_id: str,
    language: str,
    cached: bool,
    api_key_id: uuid.UUID | None = None,
) -> Usage | None:
    """Spend one credit, or return None if there are none left.

    Does not commit: the caller commits the charge together with its own writes.
    The limit is checked inside the UPDATE, so parallel requests can never both
    spend the last credit.
    """
    plan = plan_for(subscription)
    start, end = usage_period(subscription, datetime.now(UTC))
    limit = func.coalesce(UsageCounter.credit_limit, plan.credits)
    row = (
        await db.execute(
            pg_insert(UsageCounter)
            .values(user_id=user_id, period_start=start, used=1)
            .on_conflict_do_update(
                index_elements=[UsageCounter.user_id, UsageCounter.period_start],
                set_={"used": UsageCounter.used + 1},
                where=UsageCounter.used < limit,
            )
            .returning(UsageCounter.used, limit)
        )
    ).first()
    if row is None:
        return None
    db.add(
        UsageRecord(
            user_id=user_id,
            api_key_id=api_key_id,
            video_id=video_id,
            language=language,
            cached=cached,
            period_start=start,
        )
    )
    return Usage(plan, row[0], row[1], end)


async def apply_plan_change(
    db: AsyncSession,
    subscription: Subscription,
    old_price_id: str | None,
    old_period_start: datetime | None,
) -> None:
    """Adjust this month's credits after a plan change. Does not commit.

    Upgrades are charged pro rata, so the extra credits are pro rata as well.
    Downgrades fall straight to the smaller plan. Call it with the subscription
    row locked; a second call for the same change does nothing.
    """
    old = split_plan_id(plan_from_price_id(old_price_id))
    new = split_plan_id(plan_from_price_id(subscription.price_id))
    if old is None or new is None or old[0] is new[0] or not old_period_start:
        return
    if subscription.current_period_start is None or _utc(old_period_start) != _utc(
        subscription.current_period_start
    ):
        return  # a new billing period starts with the plan's full credits
    now = datetime.now(UTC)
    start, end = usage_period(subscription, now)
    if end is None:
        return
    this_period = (
        UsageCounter.user_id == subscription.user_id,
        UsageCounter.period_start == start,
    )
    if new[0].credits < old[0].credits:
        await db.execute(update(UsageCounter).where(*this_period).values(credit_limit=None))
        return
    current = await db.scalar(select(UsageCounter.credit_limit).where(*this_period))
    left = (end - now) / (end - start)
    extra = math.ceil((new[0].credits - old[0].credits) * left)
    limit = min(new[0].credits, (old[0].credits if current is None else current) + extra)
    await db.execute(
        pg_insert(UsageCounter)
        .values(user_id=subscription.user_id, period_start=start, used=0, credit_limit=limit)
        .on_conflict_do_update(
            index_elements=[UsageCounter.user_id, UsageCounter.period_start],
            set_={"credit_limit": limit},
        )
    )
