"""The public API. Authenticated with API keys only; every error is JSON."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services import transcripts, usage
from app.services.api_keys import ApiAccount, api_account

api_router = APIRouter(prefix="/v1", tags=["api"])

Account = Annotated[ApiAccount, Depends(api_account)]
Database = Annotated[AsyncSession, Depends(get_db)]


class TranscriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=2048)
    language: str = Field(default="en", pattern=r"^[A-Za-z]{2,3}([_-][A-Za-z0-9_-]{1,60})?$")


class Segment(BaseModel):
    start: float
    duration: float
    text: str


class TranscriptResponse(BaseModel):
    video_id: str
    language: str
    is_generated: bool
    cached: bool
    text: str
    segments: list[Segment]
    credits_remaining: int


class UsageResponse(BaseModel):
    plan: str
    credits_used: int
    credits_limit: int
    credits_remaining: int
    resets_at: datetime | None


@api_router.post("/transcripts")
async def create_transcript(
    payload: TranscriptRequest, account: Account, db: Database
) -> TranscriptResponse:
    served = await transcripts.serve(
        db,
        account.user_id,
        account.subscription,
        url=payload.url,
        language=payload.language,
        api_key_id=account.api_key_id,
    )
    return TranscriptResponse.model_validate(served, from_attributes=True)


@api_router.get("/usage")
async def read_usage(account: Account, db: Database) -> UsageResponse:
    current = await usage.get_usage(db, account.user_id, account.subscription)
    return UsageResponse(
        plan=current.plan.key,
        credits_used=current.used,
        credits_limit=current.limit,
        credits_remaining=current.remaining,
        resets_at=current.resets_at,
    )
