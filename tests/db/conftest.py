"""Tests against a real Postgres (see "make test"). The database is migrated
with Alembic and emptied before every test, so its name must contain "test"."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import make_url, text

from alembic import command
from alembic.config import Config
from app.core.db import AsyncSessionLocal, Base, engine
from app.models.user import Subscription, User
from app.services import api_keys, youtube
from app.services.youtube import Fetched, FetchError, Track
from main import app

URL = os.environ.get("TEST_DATABASE_URL")
VIDEO = "dQw4w9WgXcQ"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"


def pytest_collection_modifyitems(items):
    if not URL:
        skip = pytest.mark.skip(reason="TEST_DATABASE_URL is not set")
        for item in items:
            if "/tests/db/" in str(item.path):
                item.add_marker(skip)


@pytest.fixture(scope="session")
def schema():
    if "test" not in (make_url(URL).database or ""):
        pytest.exit("Refusing to empty a database without 'test' in its name", 1)
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture(autouse=True)
async def clean(schema):
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
async def db():
    async with AsyncSessionLocal() as session:
        yield session


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


class YouTube:
    """Stands in for the network. Set `result` to a Fetched or an exception."""

    def __init__(self):
        tracks = [Track("en", "English", False), Track("de", "German", True)]
        segments = [{"start": 0.0, "duration": 2.5, "text": "Hello\nthere"}]
        self.result = Fetched(tracks, tracks[0], segments, 57_000)
        self.calls = []
        self.before = lambda: None

    def __call__(self, video_id, language):
        self.calls.append((video_id, language))
        self.before()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def fail(self, code, permanent):
        self.result = FetchError(code, permanent=permanent, bytes_used=43_000)


@pytest.fixture
def yt(monkeypatch):
    fake = YouTube()
    monkeypatch.setattr(youtube, "_fetch_blocking", fake)
    return fake


@pytest.fixture
def make_user(db):
    async def make(price_id: str | None = None, **values) -> User:
        now = datetime.now(UTC)
        user = User(name="Test", email=f"{uuid.uuid4()}@test.dev", google_sub=str(uuid.uuid4()))
        db.add(user)
        await db.flush()
        if price_id:
            paid = {
                "status": "active",
                "price_id": price_id,
                "plan_interval": "month",
                "subscription_id": f"sub_{user.id}",
                "paddle_customer_id": f"ctm_{user.id}",
                "current_period_start": now - timedelta(days=15),
                "current_period_end": now + timedelta(days=15),
            }
            values = {**paid, **values}
        db.add(Subscription(user_id=user.id, **{"status": "trial", **values}))
        await db.commit()
        return user

    return make


@pytest.fixture
def auth(db):
    async def headers(user: User) -> dict[str, str]:
        key = await api_keys.create_key(db, user.id, "test")
        return {"Authorization": f"Bearer {key}"}

    return headers
