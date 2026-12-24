"""API keys, and the dependency that authenticates /v1 requests with them."""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.errors import ApiError
from app.core.middlewares.rate_limit import hit_bucket, seconds_left
from app.core.settings import settings
from app.models.api_key import ApiKey
from app.models.user import Subscription, User
from app.services.usage import plan_for

KEY_PREFIX = "yts_"
MAX_KEYS = 5
BAD_KEYS_PER_MINUTE = 30

_bearer = HTTPBearer(auto_error=False, description="Your API key: yts_...")


def hash_key(key: str) -> str:
    # A plain hash is enough: keys are 256 random bits, not guessable passwords.
    return hashlib.sha256(key.encode()).hexdigest()


async def list_keys(db: AsyncSession, user_id: uuid.UUID) -> list[ApiKey]:
    rows = await db.scalars(
        select(ApiKey)
        .where(ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None))
        .order_by(ApiKey.created_at.desc())
    )
    return list(rows)


async def create_key(db: AsyncSession, user_id: uuid.UUID, name: str) -> str:
    """Create a key and return it. This is the only time it is readable."""
    # Lock the user so parallel requests cannot go over the limit together.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    active = await db.scalar(
        select(func.count()).where(ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None))
    )
    if (active or 0) >= MAX_KEYS:
        await db.rollback()
        raise ApiError(
            409, "TOO_MANY_KEYS", f"You can have {MAX_KEYS} keys. Revoke one first."
        )
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    db.add(
        ApiKey(
            user_id=user_id,
            name=name.strip()[:60] or "API key",
            prefix=key[:10],
            key_hash=hash_key(key),
        )
    )
    await db.commit()
    return key


async def revoke_key(db: AsyncSession, user_id: uuid.UUID, key_id: uuid.UUID) -> bool:
    revoked = await db.scalar(
        update(ApiKey)
        .where(
            ApiKey.id == key_id, ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None)
        )
        .values(revoked_at=datetime.now(UTC))
        .returning(ApiKey.id)
    )
    await db.commit()
    return revoked is not None


async def limit_requests(
    db: AsyncSession, user_id: uuid.UUID, subscription: Subscription | None
) -> None:
    """The plan's requests per minute, shared by all keys of the account."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    plan = plan_for(subscription)
    count = await hit_bucket(db, f"api:{user_id}")
    await db.commit()
    if count > plan.per_minute:
        raise ApiError(
            429,
            "RATE_LIMITED",
            f"The {plan.name} plan allows {plan.per_minute} requests per minute.",
            headers={"Retry-After": str(seconds_left())},
        )


@dataclass(frozen=True, slots=True)
class ApiAccount:
    user_id: uuid.UUID
    api_key_id: uuid.UUID
    subscription: Subscription | None


async def api_account(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> ApiAccount:
    """Authenticate `Authorization: Bearer yts_...` and apply the rate limit."""
    row = None
    if credentials and credentials.credentials.startswith(KEY_PREFIX):
        row = (
            await db.execute(
                select(ApiKey, Subscription)
                .join(User, User.id == ApiKey.user_id)
                .outerjoin(Subscription, Subscription.user_id == User.id)
                .where(
                    ApiKey.key_hash == hash_key(credentials.credentials),
                    ApiKey.revoked_at.is_(None),
                    User.is_active,
                )
            )
        ).first()
    if row is None:
        await _reject_key(request, db)
    key, subscription = row
    now = datetime.now(UTC)
    if key.last_used_at is None or now - key.last_used_at > timedelta(minutes=1):
        key.last_used_at = now
    await limit_requests(db, key.user_id, subscription)
    await db.commit()
    return ApiAccount(key.user_id, key.id, subscription)


async def _reject_key(request: Request, db: AsyncSession) -> None:
    ip = request.client.host if request.client else "unknown"
    count = await hit_bucket(db, f"badkey:{ip}")
    await db.commit()
    if settings.RATE_LIMIT_ENABLED and count > BAD_KEYS_PER_MINUTE:
        raise ApiError(
            429,
            "RATE_LIMITED",
            "Too many requests with an invalid API key.",
            headers={"Retry-After": str(seconds_left())},
        )
    raise ApiError(
        401,
        "INVALID_API_KEY",
        "Send a valid API key as 'Authorization: Bearer yts_...'.",
        headers={"WWW-Authenticate": "Bearer"},
    )
