"""SQLModel database schema and normalization utilities."""

import re
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import Column, ForeignKey, Index, Integer
from sqlmodel import Field, Relationship, SQLModel


def utcnow() -> datetime:
    """Return current UTC timestamp as a naive datetime for consistent SQLite storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ensure_utc_naive(dt: Optional[datetime]) -> Optional[datetime]:
    """Convert timezone-aware datetimes to naive UTC for consistent SQLite comparisons."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def slugify(value: str) -> str:
    """Create a URL- and query-friendly lowercase slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", value.strip().lower()).strip("_")
    return cleaned or "unnamed"


def normalize_tag(tag: str) -> str:
    """Normalize a booru-style tag (lowercase, underscores, stripped punctuation)."""
    cleaned = tag.strip().lower()
    if cleaned.startswith(("#", "+", "-")):
        cleaned = cleaned[1:]
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"[^a-z0-9_.:/-]", "", cleaned)
    return cleaned.strip("_")


class MediaTag(SQLModel, table=True):
    """Association table linking media items and tags."""

    __tablename__ = "media_tags"

    media_item_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("media_items.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )
    tag_id: int = Field(
        sa_column=Column(
            Integer,
            ForeignKey("tags.id", ondelete="CASCADE"),
            primary_key=True,
        )
    )


class Subject(SQLModel, table=True):
    """A tracked creator, character, topic, or collection subject."""

    __tablename__ = "subjects"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True, max_length=200)
    slug: str = Field(index=True, unique=True, max_length=200)
    description: Optional[str] = Field(default=None, max_length=1000)
    created_at: datetime = Field(default_factory=utcnow)

    media_items: List["MediaItem"] = Relationship(back_populates="subject")
    subscriptions: List["Subscription"] = Relationship(back_populates="subject")


class Tag(SQLModel, table=True):
    """Normalized tag applied to media items."""

    __tablename__ = "tags"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True, max_length=120)

    media_items: List["MediaItem"] = Relationship(
        back_populates="tags",
        link_model=MediaTag,
    )


class MediaItem(SQLModel, table=True):
    """A cataloged image or video stored locally with provenance metadata."""

    __tablename__ = "media_items"
    __table_args__ = (
        Index("ix_media_items_source_post", "source_name", "post_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    subject_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("subjects.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    file_path: str = Field(max_length=500)
    thumb_path: Optional[str] = Field(default=None, max_length=500)
    media_type: str = Field(index=True, max_length=32)  # "image" or "video"
    sha256_hash: str = Field(index=True, unique=True, max_length=64)
    file_size: int = Field(default=0)
    width: Optional[int] = Field(default=None)
    height: Optional[int] = Field(default=None)
    duration: Optional[float] = Field(default=None)
    title: Optional[str] = Field(default=None, max_length=500)
    source_name: str = Field(index=True, max_length=64)
    source_url: Optional[str] = Field(default=None, index=True, max_length=1000)
    post_id: Optional[str] = Field(default=None, index=True, max_length=255)
    posted_at: Optional[datetime] = Field(default=None, index=True)
    downloaded_at: datetime = Field(default_factory=utcnow, index=True)

    subject: Optional[Subject] = Relationship(back_populates="media_items")
    tags: List[Tag] = Relationship(
        back_populates="media_items",
        link_model=MediaTag,
    )


class Subscription(SQLModel, table=True):
    """A tracked profile, feed, or search query polled on an interval."""

    __tablename__ = "subscriptions"

    id: Optional[int] = Field(default=None, primary_key=True)
    subject_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("subjects.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    adapter_name: str = Field(index=True, max_length=64)
    target_url_or_query: str = Field(max_length=1000)
    interval_minutes: int = Field(default=60, ge=1)
    active: bool = Field(default=True, index=True)
    last_checked_at: Optional[datetime] = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utcnow)

    subject: Optional[Subject] = Relationship(back_populates="subscriptions")
    job_logs: List["JobLog"] = Relationship(back_populates="subscription")


class JobLog(SQLModel, table=True):
    """Execution record for background syncs and manual download jobs."""

    __tablename__ = "job_logs"

    id: Optional[int] = Field(default=None, primary_key=True)
    subscription_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            Integer,
            ForeignKey("subscriptions.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    job_type: str = Field(default="subscription_sync", max_length=64)
    adapter_name: str = Field(max_length=64)
    target: str = Field(max_length=1000)
    status: str = Field(default="running", index=True, max_length=32)
    items_found: int = Field(default=0)
    items_downloaded: int = Field(default=0)
    items_skipped: int = Field(default=0)
    message: Optional[str] = Field(default=None, max_length=2000)
    started_at: datetime = Field(default_factory=utcnow, index=True)
    finished_at: Optional[datetime] = Field(default=None)

    subscription: Optional[Subscription] = Relationship(back_populates="job_logs")
