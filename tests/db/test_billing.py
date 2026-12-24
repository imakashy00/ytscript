import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.errors import ApiError
from app.core.settings import settings
from app.models.user import Subscription
from app.routes import subscription as billing
from app.services import api_keys, usage
from app.services.subscription import handle_subscription_sync


async def sub_of(db, user) -> Subscription:
    return await db.scalar(
        select(Subscription)
        .where(Subscription.user_id == user.id)
        .execution_options(populate_existing=True)
    )


async def credits(db, user):
    return await usage.get_usage(db, user.id, await sub_of(db, user))


async def spend(db, user, count=1):
    sub = await sub_of(db, user)
    for _ in range(count):
        await usage.charge(
            db, user.id, sub, video_id="a" * 11, language="en", cached=True
        )
    await db.commit()


def paddle(user, sub, price_id, **changes):
    payload = {
        "id": sub.subscription_id or "sub_new",
        "customer_id": sub.paddle_customer_id or "ctm_new",
        "status": "active",
        "custom_data": {"user_id": str(user.id)},
        "items": [{"price": {"id": price_id}}],
        "billing_cycle": {"interval": "month"},
        "current_billing_period": {
            "starts_at": sub.current_period_start.isoformat(),
            "ends_at": sub.current_period_end.isoformat(),
        }
        if sub.current_period_start
        else {
            "starts_at": datetime.now(UTC).isoformat(),
            "ends_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        },
        "scheduled_change": None,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    return {**payload, **changes}


async def sync(db, payload):
    await handle_subscription_sync(payload, db)
    await db.commit()


async def test_buying_a_plan_gives_all_its_credits(db, make_user):
    user = await make_user()
    await spend(db, user, 7)
    await sync(db, paddle(user, await sub_of(db, user), "pri_starter_monthly"))
    now = await credits(db, user)
    assert (now.plan.key, now.used, now.limit) == ("starter", 0, 3_000)


async def test_an_upgrade_adds_credits_pro_rata_once(db, make_user):
    user = await make_user("pri_starter_monthly")  # 15 of ~30 days left
    await spend(db, user, 5)
    payload = paddle(user, await sub_of(db, user), "pri_scale_monthly")
    await sync(db, payload)
    first = await credits(db, user)
    assert (first.plan.key, first.used) == ("scale", 5)
    assert 3_000 + 27_000 * 0.45 < first.limit < 3_000 + 27_000 * 0.56
    await sync(db, payload)
    assert (await credits(db, user)).limit == first.limit


async def test_last_minute_upgrades_give_almost_nothing(db, make_user):
    now = datetime.now(UTC)
    user = await make_user(
        "pri_starter_monthly",
        current_period_start=now - timedelta(days=27, hours=23),
        current_period_end=now + timedelta(hours=1),
    )
    sub = await sub_of(db, user)
    _, ends = usage.usage_period(sub, now)
    await sync(db, paddle(user, sub, "pri_scale_monthly"))
    share = (ends - now) / timedelta(days=28)
    assert (await credits(db, user)).limit <= 3_000 + 27_000 * share + 1


async def test_a_downgrade_applies_now_and_cannot_be_farmed(db, make_user):
    user = await make_user("pri_scale_monthly")
    await sync(db, paddle(user, await sub_of(db, user), "pri_starter_monthly"))
    assert (await credits(db, user)).limit == 3_000
    await sync(db, paddle(user, await sub_of(db, user), "pri_scale_monthly"))
    assert (await credits(db, user)).limit < 20_000
    await sync(db, paddle(user, await sub_of(db, user), "pri_starter_monthly"))
    assert (await credits(db, user)).limit == 3_000


async def test_a_new_billing_period_starts_with_full_credits(db, make_user):
    user = await make_user("pri_starter_monthly")
    now = datetime.now(UTC)
    period = {
        "starts_at": now.isoformat(),
        "ends_at": (now + timedelta(days=365)).isoformat(),
    }
    payload = paddle(
        user, await sub_of(db, user), "pri_pro_yearly", current_billing_period=period
    )
    await sync(db, payload)
    assert (await credits(db, user)).limit == 10_000


async def test_losing_the_plan_leaves_the_unused_free_credits(db, make_user):
    user = await make_user()
    await spend(db, user, 40)
    await sync(db, paddle(user, await sub_of(db, user), "pri_pro_monthly"))
    assert (await credits(db, user)).remaining == 10_000
    await sync(db, paddle(user, await sub_of(db, user), "pri_pro_monthly", status="paused"))
    now = await credits(db, user)
    assert (now.plan.key, now.remaining) == ("free", 60)


# --- billing routes ---------------------------------------------------------


@pytest.fixture
def calls(monkeypatch, db):
    """Records Paddle requests and answers like Paddle would."""
    made = []

    async def fake(method, path, payload=None):
        made.append((method, path, payload))
        if path.endswith("/preview"):
            result = {"action": "charge", "amount": "950", "currency_code": "USD"}
            return {"update_summary": {"result": result}}
        sub = await db.scalar(
            select(Subscription).where(Subscription.subscription_id == path.split("/")[2])
        )
        data = paddle(sub, sub, payload["items"][0]["price_id"])
        return data

    monkeypatch.setattr(billing, "paddle_request", fake)
    return made


async def change(db, user, plan, preview=False):
    handler = (
        billing.handle_billing_change_plan_preview if preview else billing.handle_billing_change_plan
    )
    return await handler(billing.ChangePlanRequest(plan=plan), user, db)


async def test_upgrade_and_downgrade_billing_modes(db, make_user, calls):
    user = await make_user("pri_starter_monthly")
    preview = await change(db, user, "pro_monthly", preview=True)
    assert (preview.kind, preview.action, preview.amount_display) == ("upgrade", "charge", "9.50 USD")
    await change(db, user, "pro_monthly")
    assert calls[-1][2]["proration_billing_mode"] == "prorated_immediately"
    assert (await credits(db, user)).plan.key == "pro"

    calls.clear()
    preview = await change(db, user, "starter_monthly", preview=True)
    assert (preview.kind, preview.action, calls) == ("downgrade", "none", [])
    await change(db, user, "starter_monthly")
    assert calls[-1][2]["proration_billing_mode"] == "do_not_bill"
    assert (await credits(db, user)).limit == 3_000


async def test_yearly_to_monthly_is_refused(db, make_user, calls):
    user = await make_user("pri_pro_yearly", plan_interval="year")
    with pytest.raises(Exception, match="cancel your subscription") as error:
        await change(db, user, "pro_monthly")
    assert error.value.status_code == 409 and calls == []


async def test_signed_webhook_end_to_end(client, db, make_user):
    user = await make_user()
    body = json.dumps(
        {
            "event_id": f"evt_{uuid.uuid4()}",
            "event_type": "subscription.created",
            "occurred_at": datetime.now(UTC).isoformat(),
            "notification_id": "ntf_1",
            "data": paddle(user, await sub_of(db, user), "pri_pro_monthly"),
        }
    ).encode()
    stamp = str(int(time.time()))
    secret = settings.PADDLE_WEBHOOK_SECRET.get_secret_value().encode()
    signature = hmac.new(secret, stamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    headers = {"Paddle-Signature": f"ts={stamp};h1={signature}"}
    assert (await client.post("/webhook/paddle", content=body, headers=headers)).json() == {"ok": True}
    assert (await credits(db, user)).plan.key == "pro"
    again = await client.post("/webhook/paddle", content=body, headers=headers)
    assert again.json()["status"] == "skipped"
    bad = await client.post("/webhook/paddle", content=body + b" ", headers=headers)
    assert bad.status_code == 401


async def test_key_limit_holds_under_parallel_requests(db, make_user):
    from app.core.db import AsyncSessionLocal

    user = await make_user()

    async def create():
        async with AsyncSessionLocal() as session:
            return await api_keys.create_key(session, user.id, "key")

    results = await asyncio.gather(*(create() for _ in range(8)), return_exceptions=True)
    assert sum(isinstance(result, ApiError) for result in results) == 3
    assert len(await api_keys.list_keys(db, user.id)) == api_keys.MAX_KEYS
