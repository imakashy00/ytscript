import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from app.core.db import engine
from app.models.api_key import ApiKey
from app.models.transcript import Transcript, Video
from app.models.user import User
from app.services import api_keys
from app.services.usage import FREE_PERIOD, UsageCounter, UsageRecord

from .conftest import VIDEO, WATCH


async def ask(client, headers, url=WATCH, **body):
    return await client.post("/v1/transcripts", json={"url": url, **body}, headers=headers)


async def used(db, user) -> int:
    return await db.scalar(select(UsageCounter.used).where(UsageCounter.user_id == user.id)) or 0


async def set_used(db, user, count):
    db.add(UsageCounter(user_id=user.id, period_start=FREE_PERIOD, used=count))
    await db.commit()


async def test_first_request_fetches_and_the_second_is_stored(client, db, yt, make_user, auth):
    user = await make_user()
    headers = await auth(user)

    first = await ask(client, headers)
    assert first.status_code == 200, first.text
    assert first.json() == {
        "video_id": VIDEO,
        "language": "en",
        "is_generated": False,
        "cached": False,
        "text": "Hello there",
        "segments": [{"start": 0.0, "duration": 2.5, "text": "Hello\nthere"}],
        "credits_remaining": 99,
    }
    second = await ask(client, headers, url=f"https://youtu.be/{VIDEO}")
    assert second.json() == {**first.json(), "cached": True, "credits_remaining": 98}
    assert len(yt.calls) == 1

    records = (await db.scalars(select(UsageRecord).order_by(UsageRecord.created_at))).all()
    assert [record.cached for record in records] == [False, True]
    assert all(record.api_key_id for record in records)
    assert await db.scalar(select(Transcript.fetch_bytes)) == 57_000


async def test_usage_endpoint(client, yt, make_user, auth):
    free = await client.get("/v1/usage", headers=await auth(await make_user()))
    assert free.json() == {
        "plan": "free",
        "credits_used": 0,
        "credits_limit": 100,
        "credits_remaining": 100,
        "resets_at": None,
    }
    headers = await auth(await make_user("pri_pro_monthly"))
    await ask(client, headers)
    paid = (await client.get("/v1/usage", headers=headers)).json()
    assert (paid["plan"], paid["credits_remaining"]) == ("pro", 9_999)
    assert datetime.fromisoformat(paid["resets_at"]) > datetime.now(UTC)


async def test_the_last_credit_cannot_be_spent_twice(client, db, yt, make_user, auth):
    user = await make_user()
    headers = await auth(user)
    await ask(client, headers)
    await db.execute(update(UsageCounter).values(used=99))
    await db.commit()

    replies = await asyncio.gather(*(ask(client, headers) for _ in range(8)))
    assert sorted(reply.status_code for reply in replies) == [200] + [402] * 7
    assert await used(db, user) == 100
    assert await db.scalar(select(func.count()).select_from(UsageRecord)) == 2


async def test_no_credits_means_no_fetch(client, db, yt, make_user, auth):
    user = await make_user()
    await set_used(db, user, 100)
    reply = await ask(client, await auth(user))
    assert (reply.status_code, reply.json()["error"]["code"]) == (402, "OUT_OF_CREDITS")
    assert yt.calls == []


async def test_a_transcript_is_kept_when_the_last_credit_goes_meanwhile(
    client, db, yt, make_user, auth
):
    user = await make_user()
    await set_used(db, user, 99)
    headers = await auth(user)
    replies = await asyncio.gather(
        ask(client, headers), ask(client, headers, url="https://youtu.be/aaaaaaaaaaa")
    )
    assert sorted(reply.status_code for reply in replies) == [200, 402]
    assert await db.scalar(select(func.count()).select_from(Transcript)) == 2


async def test_simultaneous_requests_share_one_fetch(client, db, yt, make_user, auth):
    yt.before = lambda: time.sleep(0.3)
    user = await make_user()
    headers = await auth(user)
    replies = await asyncio.gather(*(ask(client, headers) for _ in range(5)))
    assert [reply.status_code for reply in replies] == [200] * 5
    assert len(yt.calls) == 1
    assert await used(db, user) == 5


async def test_the_database_connection_is_free_during_a_fetch(client, yt, make_user, auth):
    headers = await auth(await make_user("pri_scale_monthly"))
    busy = []

    def before():
        time.sleep(0.2)
        busy.append(engine.pool.checkedout())

    yt.before = before
    urls = [f"https://youtu.be/{n:011d}" for n in range(8)]
    replies = await asyncio.gather(*(ask(client, headers, url=url) for url in urls))
    assert {reply.status_code for reply in replies} == {200}
    # Only the `db` fixture's own session may still hold a connection.
    assert min(busy) <= 1


async def test_failures_are_free_and_remembered(client, db, yt, make_user, auth):
    user = await make_user()
    headers = await auth(user)
    yt.fail("CAPTIONS_UNAVAILABLE", permanent=True)
    for _ in range(2):
        reply = await ask(client, headers)
        assert (reply.status_code, reply.json()["error"]["code"]) == (404, "CAPTIONS_UNAVAILABLE")
    assert len(yt.calls) == 1
    assert await used(db, user) == 0

    await db.execute(update(Video).values(checked_at=datetime.now(UTC) - timedelta(hours=25)))
    await db.commit()
    await ask(client, headers)
    assert len(yt.calls) == 2


async def test_temporary_failures_are_free_and_not_remembered(client, db, yt, make_user, auth):
    user = await make_user()
    headers = await auth(user)
    yt.fail("SOURCE_UNAVAILABLE", permanent=False)
    for _ in range(2):
        reply = await ask(client, headers)
        assert (reply.status_code, reply.json()["error"]["code"]) == (503, "SOURCE_UNAVAILABLE")
        assert reply.headers["retry-after"] == "30"
    assert len(yt.calls) == 2
    assert await used(db, user) == 0


async def test_missing_language_lists_what_exists(client, db, yt, make_user, auth):
    user = await make_user()
    headers = await auth(user)
    yt.result.track = None
    for _ in range(2):
        reply = await ask(client, headers, language="fr")
        error = reply.json()["error"]
        assert (reply.status_code, error["code"]) == (404, "LANGUAGE_NOT_AVAILABLE")
        assert [track["language"] for track in error["available_languages"]] == ["en", "de"]
    assert len(yt.calls) == 1
    assert await used(db, user) == 0


async def test_old_transcripts_are_fetched_again(client, db, yt, make_user, auth):
    headers = await auth(await make_user())
    await ask(client, headers)
    await db.execute(update(Transcript).values(fetched_at=datetime.now(UTC) - timedelta(days=91)))
    await db.commit()
    assert (await ask(client, headers)).json()["cached"] is False
    assert (await ask(client, headers)).json()["cached"] is True
    assert await db.scalar(select(func.count()).select_from(Transcript)) == 1


async def test_failed_lookups_are_capped(client, yt, make_user, auth):
    # Pro allows 120 requests a minute, so the hourly cap of 200 is set lower here.
    headers = await auth(await make_user())
    yt.fail("VIDEO_UNAVAILABLE", permanent=True)
    from app.core import plans

    limit = plans.FREE.failed_per_hour
    object.__setattr__(plans.FREE, "failed_per_hour", 3)
    try:
        codes = [
            (await ask(client, headers, url=f"https://youtu.be/{n:011d}")).status_code
            for n in range(4)
        ]
    finally:
        object.__setattr__(plans.FREE, "failed_per_hour", limit)
    assert codes == [404, 404, 404, 429]
    assert len(yt.calls) == 3


async def test_rate_limit_is_per_account(client, db, yt, make_user, auth):
    user = await make_user()
    first, second = await auth(user), await auth(user)
    replies = [await client.get("/v1/usage", headers=h) for h in [first, second] * 6]
    limited = [reply for reply in replies if reply.status_code == 429]
    # 12 requests against 10 a minute; fewer only if the clock's minute turned.
    assert len(limited) in (0, 1, 2)
    if limited:
        assert limited[0].json()["error"]["code"] == "RATE_LIMITED"
        assert 0 < int(limited[0].headers["retry-after"]) <= 60
    other = await client.get("/v1/usage", headers=await auth(await make_user()))
    assert other.status_code == 200


@pytest.mark.parametrize("header", [None, "Bearer yts_wrong", "Bearer other", "Basic abc"])
async def test_bad_keys(client, header):
    headers = {"Authorization": header} if header else {}
    reply = await ask(client, headers)
    assert (reply.status_code, reply.json()["error"]["code"]) == (401, "INVALID_API_KEY")
    assert "set-cookie" not in reply.headers


async def test_revoked_keys_and_disabled_accounts_stop_working(client, db, yt, make_user, auth):
    user, stranger = await make_user(), await make_user()
    headers = await auth(user)
    key = await db.scalar(select(ApiKey))
    assert key.key_hash not in headers["Authorization"]
    assert not await api_keys.revoke_key(db, stranger.id, key.id)
    assert (await client.get("/v1/usage", headers=headers)).status_code == 200
    assert await api_keys.revoke_key(db, user.id, key.id)
    assert (await client.get("/v1/usage", headers=headers)).status_code == 401

    headers = await auth(user)
    await db.execute(update(User).where(User.id == user.id).values(is_active=False))
    await db.commit()
    assert (await client.get("/v1/usage", headers=headers)).status_code == 401


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({}, "INVALID_REQUEST"),
        ({"url": "https://example.com"}, "INVALID_URL"),
        ({"url": WATCH, "language": "english please"}, "INVALID_REQUEST"),
        ({"url": WATCH, "lang": "en"}, "INVALID_REQUEST"),
    ],
)
async def test_bad_requests_are_json(client, yt, make_user, auth, body, code):
    headers = {**await auth(await make_user()), "Accept": "text/html"}
    reply = await client.post("/v1/transcripts", json=body, headers=headers)
    assert (reply.status_code, reply.json()["error"]["code"]) == (422, code)
    assert yt.calls == []


async def test_unknown_routes_are_json(client):
    assert (await client.get("/v1/nope")).json()["error"]["code"] == "NOT_FOUND"
    assert (await client.get("/v1/transcripts")).json()["error"]["code"] == "METHOD_NOT_ALLOWED"
