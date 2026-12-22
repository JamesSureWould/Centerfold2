"""Pydantic request and response schemas for the REST API."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class SubjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=1000)


class SubjectUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=1000)


class SubjectOut(BaseModel):
    id: int
    name: str
    slug: str
    description: Optional[str] = None
    created_at: datetime
    media_count: int = 0
    subscription_count: int = 0


class TagOut(BaseModel):
    id: int
    name: str
    count: int = 0


class MediaSubjectRef(BaseModel):
    id: int
    name: str
    slug: str


class MediaItemOut(BaseModel):
    id: int
    subject: Optional[MediaSubjectRef] = None
    file_path: str
    thumb_path: Optional[str] = None
    media_url: str
    thumb_url: Optional[str] = None
    media_type: str
    sha256_hash: str
    file_size: int
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    title: Optional[str] = None
    source_name: str
    source_url: Optional[str] = None
    post_id: Optional[str] = None
    posted_at: Optional[datetime] = None
    downloaded_at: datetime
    tags: list[str] = Field(default_factory=list)


class MediaPageOut(BaseModel):
    items: list[MediaItemOut]
    total: int
    page: int
    page_size: int
    pages: int
    query: str = ""


class MediaUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=500)
    subject_id: Optional[int] = None
    subject_name: Optional[str] = Field(default=None, max_length=200)
    clear_subject: bool = False
    tags: Optional[list[str]] = None
    add_tags: Optional[list[str]] = None
    remove_tags: Optional[list[str]] = None


class BulkTagRequest(BaseModel):
    media_ids: list[int] = Field(min_length=1)
    add_tags: list[str] = Field(default_factory=list)
    remove_tags: list[str] = Field(default_factory=list)
    subject_id: Optional[int] = None
    subject_name: Optional[str] = None
    clear_subject: bool = False


class BulkDeleteRequest(BaseModel):
    media_ids: list[int] = Field(min_length=1)


class DiscoverSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    adapters: list[str] = Field(default_factory=list)
    limit: int = Field(default=12, ge=1, le=50)


class DiscoverItemOut(BaseModel):
    post_id: str
    source_name: str
    source_url: str
    download_url: str
    title: Optional[str] = None
    media_type: str
    preview_url: Optional[str] = None
    author: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    posted_at: Optional[datetime] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    already_cataloged: bool = False


class DiscoverSearchResponse(BaseModel):
    query: str
    results: list[DiscoverItemOut]
    errors: dict[str, str] = Field(default_factory=dict)


class DiscoverDownloadRequest(BaseModel):
    adapter_name: str = Field(min_length=1, max_length=64)
    target_url_or_query: str = Field(min_length=1, max_length=1000)
    subject_id: Optional[int] = None
    subject_name: Optional[str] = Field(default=None, max_length=200)
    tags: list[str] = Field(default_factory=list)
    limit: int = Field(default=10, ge=1, le=100)
    sync: bool = False


class SubscriptionCreate(BaseModel):
    subject_id: Optional[int] = None
    subject_name: Optional[str] = Field(default=None, max_length=200)
    adapter_name: str = Field(min_length=1, max_length=64)
    target_url_or_query: str = Field(min_length=1, max_length=1000)
    interval_minutes: int = Field(default=60, ge=1, le=10080)
    active: bool = True


class SubscriptionUpdate(BaseModel):
    subject_id: Optional[int] = None
    subject_name: Optional[str] = Field(default=None, max_length=200)
    clear_subject: bool = False
    adapter_name: Optional[str] = Field(default=None, max_length=64)
    target_url_or_query: Optional[str] = Field(default=None, min_length=1, max_length=1000)
    interval_minutes: Optional[int] = Field(default=None, ge=1, le=10080)
    active: Optional[bool] = None


class SubscriptionOut(BaseModel):
    id: int
    subject: Optional[MediaSubjectRef] = None
    adapter_name: str
    target_url_or_query: str
    interval_minutes: int
    active: bool
    last_checked_at: Optional[datetime] = None
    created_at: datetime
    is_running: bool = False
    last_job_status: Optional[str] = None
    last_job_message: Optional[str] = None


class JobLogOut(BaseModel):
    id: int
    subscription_id: Optional[int] = None
    job_type: str
    adapter_name: str
    target: str
    status: str
    items_found: int
    items_downloaded: int
    items_skipped: int
    message: Optional[str] = None
    started_at: datetime
    finished_at: Optional[datetime] = None


class StatsOut(BaseModel):
    total_media: int
    total_images: int
    total_videos: int
    total_subjects: int
    total_tags: int
    active_subscriptions: int
    total_subscriptions: int
    total_storage_bytes: int
