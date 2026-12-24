import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.user import UUID_PRIMARY_KEY


class Video(Base):
    """What YouTube last told us about a video: its caption tracks, or why it has
    none. Lets repeat requests for impossible videos fail without a fetch."""

    __tablename__ = "videos"

    video_id: Mapped[str] = mapped_column(String(11), primary_key=True)
    # [{"language": "en", "name": "English", "is_generated": false}, ...]
    tracks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    error_code: Mapped[str | None] = mapped_column(String(40))
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class Transcript(Base):
    __tablename__ = "transcripts"
    __table_args__ = (
        UniqueConstraint(
            "video_id", "language", "is_generated", name="uq_transcripts_track"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    video_id: Mapped[str] = mapped_column(String(11), nullable=False)
    language: Mapped[str] = mapped_column(String(64), nullable=False)
    is_generated: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # [{"start": 0.0, "duration": 2.4, "text": "..."}, ...]
    segments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    # Proxy data this fetch used, all attempts included. Feeds the cost check.
    fetch_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
