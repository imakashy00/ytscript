"""Serving a transcript: stored if we have it, fetched if we don't.

A fetched transcript and its credit are saved in one commit. The database
connection is released while YouTube is being fetched, so slow fetches cannot
use up the connection pool.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.core.middlewares.rate_limit import bucket_count, hit_bucket, seconds_left
from app.core.settings import settings
from app.models.transcript import Transcript, Video
from app.models.user import Subscription
from app.services import usage, youtube
from app.services.youtube import Fetched, FetchError, Track, select_track

HOUR = 3600
# How long "this video has no such captions" is believed before looking again.
CAPTIONS_RECHECK = timedelta(hours=24)
# Shorter for videos that cannot be played: private, upcoming and so on.
VIDEO_RECHECK = timedelta(hours=1)

_MESSAGES = {
    "CAPTIONS_UNAVAILABLE": "This video has no captions.",
    "VIDEO_RESTRICTED": "This video is age-restricted, so its captions can't be read.",
    "VIDEO_UNAVAILABLE": "This video is private, deleted or not available.",
}


@dataclass(frozen=True, slots=True)
class Served:
    video_id: str
    language: str
    is_generated: bool
    cached: bool
    segments: list[dict[str, Any]]
    credits_remaining: int

    @property
    def text(self) -> str:
        return " ".join(" ".join(item["text"] for item in self.segments).split())


def _video_error(code: str) -> ApiError:
    if code in _MESSAGES:
        return ApiError(404, code, _MESSAGES[code])
    return ApiError(
        503,
        youtube.SOURCE_UNAVAILABLE,
        "YouTube could not be reached. Try again in a moment. You were not charged.",
        headers={"Retry-After": "30"},
    )


def _language_error(tracks: list[Track], language: str) -> ApiError:
    return ApiError(
        404,
        "LANGUAGE_NOT_AVAILABLE",
        f"This video has no captions in {language!r}.",
        available_languages=[track.as_dict() for track in tracks],
    )


async def _find_stored(
    db: AsyncSession, video_id: str, language: str
) -> tuple[Track, list[dict[str, Any]]] | None:
    """The stored transcript, or None if it has to be fetched. Raises when we
    know from a recent check that this request cannot succeed."""
    video = await db.get(Video, video_id)
    if video is None:
        return None
    age = datetime.now(UTC) - video.checked_at
    if video.error_code:
        recheck = (
            CAPTIONS_RECHECK
            if video.error_code == "CAPTIONS_UNAVAILABLE"
            else VIDEO_RECHECK
        )
        if age < recheck:
            raise _video_error(video.error_code)
        return None
    tracks = [Track(**item) for item in video.tracks]
    track = select_track(tracks, language)
    if track is None:
        if age < CAPTIONS_RECHECK:
            raise _language_error(tracks, language)
        return None
    oldest = datetime.now(UTC) - timedelta(days=settings.TRANSCRIPT_MAX_AGE_DAYS)
    segments = await db.scalar(
        select(Transcript.segments).where(
            Transcript.video_id == video_id,
            Transcript.language == track.language,
            Transcript.is_generated == track.is_generated,
            Transcript.fetched_at > oldest,
        )
    )
    return None if segments is None else (track, segments)


async def _save_video(
    db: AsyncSession, video_id: str, tracks: list[Track], error_code: str | None = None
) -> None:
    values = {
        "tracks": [track.as_dict() for track in tracks],
        "error_code": error_code,
        "checked_at": datetime.now(UTC),
    }
    await db.execute(
        pg_insert(Video)
        .values(video_id=video_id, **values)
        .on_conflict_do_update(index_elements=[Video.video_id], set_=values)
    )


async def _save_transcript(db: AsyncSession, video_id: str, fetched: Fetched) -> None:
    assert fetched.track is not None
    values = {
        "segments": fetched.segments,
        "fetch_bytes": fetched.bytes_used,
        "fetched_at": datetime.now(UTC),
    }
    await db.execute(
        pg_insert(Transcript)
        .values(
            video_id=video_id,
            language=fetched.track.language,
            is_generated=fetched.track.is_generated,
            **values,
        )
        .on_conflict_do_update(constraint="uq_transcripts_track", set_=values)
    )


async def serve(
    db: AsyncSession,
    user_id: uuid.UUID,
    subscription: Subscription | None,
    *,
    url: str,
    language: str,
    api_key_id: uuid.UUID | None = None,
) -> Served:
    """Return a transcript and charge one credit. Raises ApiError, uncharged."""
    video_id = youtube.parse_video_id(url)
    if video_id is None:
        raise ApiError(422, "INVALID_URL", "This is not a YouTube video URL.")

    balance = await usage.get_usage(db, user_id, subscription)
    if balance.remaining == 0:
        raise usage.out_of_credits(balance)

    stored = await _find_stored(db, video_id, language)
    if stored:
        track, segments = stored
    else:
        track, segments = await _fetch_and_store(
            db, user_id, balance.plan.failed_per_hour, video_id, language
        )

    charged = await usage.charge(
        db,
        user_id,
        subscription,
        video_id=video_id,
        language=track.language,
        cached=stored is not None,
        api_key_id=api_key_id,
    )
    # Also when nothing was charged: a parallel request took the last credit, but
    # the transcript is paid for and worth keeping.
    await db.commit()
    if charged is None:
        raise usage.out_of_credits(await usage.get_usage(db, user_id, subscription))
    return Served(
        video_id=video_id,
        language=track.language,
        is_generated=track.is_generated,
        cached=stored is not None,
        segments=segments,
        credits_remaining=charged.remaining,
    )


async def _fetch_and_store(
    db: AsyncSession,
    user_id: uuid.UUID,
    failed_per_hour: int,
    video_id: str,
    language: str,
) -> tuple[Track, list[dict[str, Any]]]:
    """Fetch and write the result. A success is left for the caller to commit."""
    failures = f"failed:{user_id}"
    if await bucket_count(db, failures, HOUR) >= failed_per_hour:
        raise ApiError(
            429,
            "TOO_MANY_FAILED_LOOKUPS",
            "Too many requests for videos without usable captions. Try again later.",
            headers={"Retry-After": str(seconds_left(HOUR))},
        )
    await db.commit()  # gives the connection back to the pool during the fetch

    try:
        fetched = await youtube.fetch(video_id, language)
    except FetchError as exc:
        if exc.permanent:
            await _save_video(db, video_id, [], exc.code)
            await hit_bucket(db, failures, HOUR)
            await db.commit()
        raise _video_error(exc.code) from None

    await _save_video(db, video_id, fetched.tracks)
    if fetched.track is None:
        await hit_bucket(db, failures, HOUR)
        await db.commit()
        raise _language_error(fetched.tracks, language)
    await _save_transcript(db, video_id, fetched)
    return fetched.track, fetched.segments
