"""REST API router for gallery search, discovery, downloads, tags, subscriptions, and logs."""

from __future__ import annotations

import math
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from sqlalchemy import asc, desc, func
from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

from app.adapters.base import AdapterError, AdapterInfo
from app.adapters.registry import AdapterRegistry, get_registry
from app.database import get_session
from app.models import (
    JobLog,
    MediaItem,
    MediaTag,
    Subject,
    Subscription,
    Tag,
    normalize_tag,
    slugify,
)
from app.schemas import (
    BulkDeleteRequest,
    BulkTagRequest,
    DiscoverDownloadRequest,
    DiscoverItemOut,
    DiscoverSearchRequest,
    DiscoverSearchResponse,
    JobLogOut,
    MediaItemOut,
    MediaPageOut,
    MediaSubjectRef,
    MediaUpdateRequest,
    StatsOut,
    SubjectCreate,
    SubjectOut,
    SubjectUpdate,
    SubscriptionCreate,
    SubscriptionOut,
    SubscriptionUpdate,
    TagOut,
)
from app.services.media_processor import MediaProcessor
from app.services.scheduler import SyncService
from app.services.search_parser import apply_booru_query, parse_booru_query

router = APIRouter(prefix="/api", tags=["api"])


def _get_registry(request: Request) -> AdapterRegistry:
    return getattr(request.app.state, "registry", None) or get_registry()


def _get_processor(request: Request) -> MediaProcessor:
    proc = getattr(request.app.state, "processor", None)
    if proc is not None:
        return proc
    return MediaProcessor()


def _get_sync_service(request: Request) -> SyncService:
    svc = getattr(request.app.state, "sync_service", None)
    if svc is not None:
        return svc
    return SyncService()


def _serialize_media_item(item: MediaItem) -> MediaItemOut:
    subject_ref = (
        MediaSubjectRef(id=item.subject.id, name=item.subject.name, slug=item.subject.slug)
        if item.subject is not None and item.subject.id is not None
        else None
    )
    tag_names = sorted(t.name for t in (item.tags or []))
    return MediaItemOut(
        id=item.id or 0,
        subject=subject_ref,
        file_path=item.file_path,
        thumb_path=item.thumb_path,
        media_url=f"/media/{item.file_path}",
        thumb_url=f"/media/{item.thumb_path}" if item.thumb_path else f"/media/{item.file_path}",
        media_type=item.media_type,
        sha256_hash=item.sha256_hash,
        file_size=item.file_size,
        width=item.width,
        height=item.height,
        duration=item.duration,
        title=item.title,
        source_name=item.source_name,
        source_url=item.source_url,
        post_id=item.post_id,
        posted_at=item.posted_at,
        downloaded_at=item.downloaded_at,
        tags=tag_names,
    )


def _serialize_job_log(job: JobLog) -> JobLogOut:
    return JobLogOut(
        id=job.id or 0,
        subscription_id=job.subscription_id,
        job_type=job.job_type,
        adapter_name=job.adapter_name,
        target=job.target,
        status=job.status,
        items_found=job.items_found,
        items_downloaded=job.items_downloaded,
        items_skipped=job.items_skipped,
        message=job.message,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


def _serialize_subscription(
    session: Session,
    sub: Subscription,
    sync_service: SyncService,
) -> SubscriptionOut:
    subject_ref = None
    if sub.subject_id is not None:
        subj = sub.subject or session.get(Subject, sub.subject_id)
        if subj is not None and subj.id is not None:
            subject_ref = MediaSubjectRef(id=subj.id, name=subj.name, slug=subj.slug)

    last_job = session.exec(
        select(JobLog)
        .where(JobLog.subscription_id == sub.id)
        .order_by(desc(JobLog.started_at))
        .limit(1)
    ).first()

    return SubscriptionOut(
        id=sub.id or 0,
        subject=subject_ref,
        adapter_name=sub.adapter_name,
        target_url_or_query=sub.target_url_or_query,
        interval_minutes=sub.interval_minutes,
        active=sub.active,
        last_checked_at=sub.last_checked_at,
        created_at=sub.created_at,
        is_running=sync_service.is_subscription_running(sub.id) if sub.id else False,
        last_job_status=last_job.status if last_job else None,
        last_job_message=last_job.message if last_job else None,
    )


# ---------------------------------------------------------------------------
# Stats & Adapters
# ---------------------------------------------------------------------------


@router.get("/stats", response_model=StatsOut)
def get_stats(session: Session = Depends(get_session)) -> StatsOut:
    total_media = session.exec(select(func.count(MediaItem.id))).one()
    total_images = session.exec(
        select(func.count(MediaItem.id)).where(MediaItem.media_type == "image")
    ).one()
    total_videos = session.exec(
        select(func.count(MediaItem.id)).where(MediaItem.media_type == "video")
    ).one()
    total_subjects = session.exec(select(func.count(Subject.id))).one()
    total_tags = session.exec(select(func.count(Tag.id))).one()
    total_subscriptions = session.exec(select(func.count(Subscription.id))).one()
    active_subscriptions = session.exec(
        select(func.count(Subscription.id)).where(Subscription.active.is_(True))
    ).one()
    total_bytes = session.exec(select(func.coalesce(func.sum(MediaItem.file_size), 0))).one()

    return StatsOut(
        total_media=int(total_media or 0),
        total_images=int(total_images or 0),
        total_videos=int(total_videos or 0),
        total_subjects=int(total_subjects or 0),
        total_tags=int(total_tags or 0),
        active_subscriptions=int(active_subscriptions or 0),
        total_subscriptions=int(total_subscriptions or 0),
        total_storage_bytes=int(total_bytes or 0),
    )


@router.get("/adapters", response_model=list[AdapterInfo])
def list_adapters(registry: AdapterRegistry = Depends(_get_registry)) -> list[AdapterInfo]:
    return registry.list_info()


# ---------------------------------------------------------------------------
# Gallery / Media Items
# ---------------------------------------------------------------------------


@router.get("/media", response_model=MediaPageOut)
def list_media(
    q: str = Query(default="", description="Booru-style search query"),
    subject_id: Optional[int] = Query(default=None),
    sort: str = Query(default="newest", pattern="^(newest|oldest|posted|largest|random)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=36, ge=1, le=200),
    session: Session = Depends(get_session),
) -> MediaPageOut:
    parsed = parse_booru_query(q)
    base_stmt = apply_booru_query(select(MediaItem), parsed)
    if subject_id is not None:
        base_stmt = base_stmt.where(MediaItem.subject_id == subject_id)

    count_stmt = select(func.count()).select_from(base_stmt.subquery())
    total = int(session.exec(count_stmt).one() or 0)
    pages = max(1, math.ceil(total / page_size)) if total else 1

    order_map = {
        "newest": (desc(MediaItem.downloaded_at), desc(MediaItem.id)),
        "oldest": (asc(MediaItem.downloaded_at), asc(MediaItem.id)),
        "posted": (desc(MediaItem.posted_at), desc(MediaItem.downloaded_at)),
        "largest": (desc(MediaItem.file_size), desc(MediaItem.id)),
        "random": (func.random(),),
    }

    items_stmt = (
        base_stmt.options(selectinload(MediaItem.tags), selectinload(MediaItem.subject))
        .order_by(*order_map[sort])
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = session.exec(items_stmt).all()

    return MediaPageOut(
        items=[_serialize_media_item(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        query=q,
    )


@router.get("/media/{media_id}", response_model=MediaItemOut)
def get_media_item(media_id: int, session: Session = Depends(get_session)) -> MediaItemOut:
    stmt = (
        select(MediaItem)
        .where(MediaItem.id == media_id)
        .options(selectinload(MediaItem.tags), selectinload(MediaItem.subject))
    )
    item = session.exec(stmt).first()
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media item not found")
    return _serialize_media_item(item)


@router.patch("/media/{media_id}", response_model=MediaItemOut)
def update_media_item(
    media_id: int,
    payload: MediaUpdateRequest,
    session: Session = Depends(get_session),
    processor: MediaProcessor = Depends(_get_processor),
) -> MediaItemOut:
    stmt = (
        select(MediaItem)
        .where(MediaItem.id == media_id)
        .options(selectinload(MediaItem.tags), selectinload(MediaItem.subject))
    )
    item = session.exec(stmt).first()
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media item not found")

    if payload.title is not None:
        item.title = payload.title.strip() or None

    if payload.clear_subject:
        item.subject_id = None
    elif payload.subject_id is not None:
        subject = session.get(Subject, payload.subject_id)
        if subject is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
        item.subject_id = subject.id
    elif payload.subject_name and payload.subject_name.strip():
        subject = processor.get_or_create_subject(session, payload.subject_name)
        item.subject_id = subject.id

    if payload.tags is not None:
        new_tags = processor.get_or_create_tags(session, payload.tags)
        _replace_item_tags(session, item.id, [t.id for t in new_tags if t.id is not None])
    else:
        if payload.add_tags:
            tags_to_add = processor.get_or_create_tags(session, payload.add_tags)
            _add_item_tags(session, item.id, [t.id for t in tags_to_add if t.id is not None])
        if payload.remove_tags:
            _remove_item_tags_by_name(session, item.id, payload.remove_tags)

    session.add(item)
    session.commit()

    refreshed = session.exec(
        select(MediaItem)
        .where(MediaItem.id == media_id)
        .options(selectinload(MediaItem.tags), selectinload(MediaItem.subject))
    ).one()
    return _serialize_media_item(refreshed)


@router.delete("/media/{media_id}", status_code=status.HTTP_200_OK)
def delete_media_item(
    media_id: int,
    session: Session = Depends(get_session),
    processor: MediaProcessor = Depends(_get_processor),
) -> dict[str, object]:
    item = session.get(MediaItem, media_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Media item not found")
    processor.delete_media_item(session, item)
    return {"deleted": True, "id": media_id}


@router.post("/media/bulk-tags")
def bulk_edit_tags(
    payload: BulkTagRequest,
    session: Session = Depends(get_session),
    processor: MediaProcessor = Depends(_get_processor),
) -> dict[str, object]:
    items = session.exec(select(MediaItem).where(MediaItem.id.in_(payload.media_ids))).all()
    if not items:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No matching media items")

    resolved_subject_id: Optional[int] = None
    update_subject = False
    if payload.clear_subject:
        update_subject = True
        resolved_subject_id = None
    elif payload.subject_id is not None:
        subj = session.get(Subject, payload.subject_id)
        if subj is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
        update_subject = True
        resolved_subject_id = subj.id
    elif payload.subject_name and payload.subject_name.strip():
        subj = processor.get_or_create_subject(session, payload.subject_name)
        update_subject = True
        resolved_subject_id = subj.id

    add_tag_objs = processor.get_or_create_tags(session, payload.add_tags) if payload.add_tags else []
    add_tag_ids = [t.id for t in add_tag_objs if t.id is not None]

    for item in items:
        if item.id is None:
            continue
        if update_subject:
            item.subject_id = resolved_subject_id
            session.add(item)
        if add_tag_ids:
            _add_item_tags(session, item.id, add_tag_ids)
        if payload.remove_tags:
            _remove_item_tags_by_name(session, item.id, payload.remove_tags)

    session.commit()
    return {
        "updated": len(items),
        "added_tags": [t.name for t in add_tag_objs],
        "removed_tags": [normalize_tag(t) for t in payload.remove_tags if normalize_tag(t)],
    }


@router.post("/media/bulk-delete")
def bulk_delete_media(
    payload: BulkDeleteRequest,
    session: Session = Depends(get_session),
    processor: MediaProcessor = Depends(_get_processor),
) -> dict[str, int]:
    items = session.exec(select(MediaItem).where(MediaItem.id.in_(payload.media_ids))).all()
    deleted_count = 0
    for item in items:
        processor.delete_media_item(session, item)
        deleted_count += 1
    return {"deleted": deleted_count}


def _replace_item_tags(session: Session, media_id: int, tag_ids: list[int]) -> None:
    existing_links = session.exec(
        select(MediaTag).where(MediaTag.media_item_id == media_id)
    ).all()
    for link in existing_links:
        session.delete(link)
    session.flush()
    for tid in dict.fromkeys(tag_ids):
        session.add(MediaTag(media_item_id=media_id, tag_id=tid))


def _add_item_tags(session: Session, media_id: int, tag_ids: list[int]) -> None:
    existing = set(
        session.exec(
            select(MediaTag.tag_id).where(MediaTag.media_item_id == media_id)
        ).all()
    )
    for tid in dict.fromkeys(tag_ids):
        if tid not in existing:
            session.add(MediaTag(media_item_id=media_id, tag_id=tid))


def _remove_item_tags_by_name(session: Session, media_id: int, tag_names: list[str]) -> None:
    normalized = [normalize_tag(t) for t in tag_names if normalize_tag(t)]
    if not normalized:
        return
    tag_ids = session.exec(select(Tag.id).where(Tag.name.in_(normalized))).all()
    if not tag_ids:
        return
    links = session.exec(
        select(MediaTag).where(
            MediaTag.media_item_id == media_id,
            MediaTag.tag_id.in_(tag_ids),
        )
    ).all()
    for link in links:
        session.delete(link)


# ---------------------------------------------------------------------------
# Subjects & Tags
# ---------------------------------------------------------------------------


@router.get("/subjects", response_model=list[SubjectOut])
def list_subjects(session: Session = Depends(get_session)) -> list[SubjectOut]:
    subjects = session.exec(select(Subject).order_by(asc(Subject.name))).all()
    media_counts = dict(
        session.exec(
            select(MediaItem.subject_id, func.count(MediaItem.id))
            .where(MediaItem.subject_id.is_not(None))
            .group_by(MediaItem.subject_id)
        ).all()
    )
    sub_counts = dict(
        session.exec(
            select(Subscription.subject_id, func.count(Subscription.id))
            .where(Subscription.subject_id.is_not(None))
            .group_by(Subscription.subject_id)
        ).all()
    )
    return [
        SubjectOut(
            id=s.id or 0,
            name=s.name,
            slug=s.slug,
            description=s.description,
            created_at=s.created_at,
            media_count=int(media_counts.get(s.id, 0)),
            subscription_count=int(sub_counts.get(s.id, 0)),
        )
        for s in subjects
    ]


@router.post("/subjects", response_model=SubjectOut, status_code=status.HTTP_201_CREATED)
def create_subject(
    payload: SubjectCreate,
    session: Session = Depends(get_session),
) -> SubjectOut:
    name = payload.name.strip()
    slug = slugify(name)
    existing = session.exec(
        select(Subject).where((Subject.name == name) | (Subject.slug == slug))
    ).first()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Subject '{existing.name}' already exists.",
        )

    subject = Subject(name=name, slug=slug, description=payload.description)
    session.add(subject)
    session.commit()
    session.refresh(subject)
    return SubjectOut(
        id=subject.id or 0,
        name=subject.name,
        slug=subject.slug,
        description=subject.description,
        created_at=subject.created_at,
    )


@router.patch("/subjects/{subject_id}", response_model=SubjectOut)
def update_subject(
    subject_id: int,
    payload: SubjectUpdate,
    session: Session = Depends(get_session),
) -> SubjectOut:
    subject = session.get(Subject, subject_id)
    if subject is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")

    if payload.name is not None:
        new_name = payload.name.strip()
        new_slug = slugify(new_name)
        conflict = session.exec(
            select(Subject).where(
                Subject.id != subject_id,
                (Subject.name == new_name) | (Subject.slug == new_slug),
            )
        ).first()
        if conflict is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Another subject '{conflict.name}' already uses that name.",
            )
        subject.name = new_name
        subject.slug = new_slug

    if payload.description is not None:
        subject.description = payload.description.strip() or None

    session.add(subject)
    session.commit()
    session.refresh(subject)

    media_count = int(
        session.exec(
            select(func.count(MediaItem.id)).where(MediaItem.subject_id == subject_id)
        ).one()
        or 0
    )
    sub_count = int(
        session.exec(
            select(func.count(Subscription.id)).where(Subscription.subject_id == subject_id)
        ).one()
        or 0
    )
    return SubjectOut(
        id=subject.id or 0,
        name=subject.name,
        slug=subject.slug,
        description=subject.description,
        created_at=subject.created_at,
        media_count=media_count,
        subscription_count=sub_count,
    )


@router.delete("/subjects/{subject_id}")
def delete_subject(subject_id: int, session: Session = Depends(get_session)) -> dict[str, object]:
    subject = session.get(Subject, subject_id)
    if subject is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
    session.delete(subject)
    session.commit()
    return {"deleted": True, "id": subject_id}


@router.get("/tags", response_model=list[TagOut])
def list_tags(
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
) -> list[TagOut]:
    stmt = (
        select(Tag.id, Tag.name, func.count(MediaTag.media_item_id).label("cnt"))
        .outerjoin(MediaTag, MediaTag.tag_id == Tag.id)
        .group_by(Tag.id)
        .order_by(desc("cnt"), asc(Tag.name))
        .limit(limit)
    )
    cleaned = normalize_tag(q)
    if cleaned:
        stmt = stmt.where(Tag.name.contains(cleaned))

    rows = session.exec(stmt).all()
    return [TagOut(id=row[0], name=row[1], count=int(row[2] or 0)) for row in rows]


# ---------------------------------------------------------------------------
# Discover & Download Queueing
# ---------------------------------------------------------------------------


@router.post("/discover/search", response_model=DiscoverSearchResponse)
def discover_search(
    payload: DiscoverSearchRequest,
    session: Session = Depends(get_session),
    registry: AdapterRegistry = Depends(_get_registry),
) -> DiscoverSearchResponse:
    target_adapters = payload.adapters or registry.names()
    results: list[DiscoverItemOut] = []
    errors: dict[str, str] = {}

    for adapter_name in target_adapters:
        if not registry.has(adapter_name):
            errors[adapter_name] = f"Unknown adapter '{adapter_name}'."
            continue
        adapter = registry.get(adapter_name)
        if not adapter.is_available():
            errors[adapter_name] = f"Adapter '{adapter_name}' CLI is not installed."
            continue
        try:
            items = adapter.search(payload.query, limit=payload.limit)
        except AdapterError as exc:
            errors[adapter_name] = str(exc)
            continue
        except Exception as exc:
            errors[adapter_name] = f"Search error: {exc}"
            continue

        for item in items:
            existing, _ = MediaProcessor.find_duplicate(
                session,
                source_name=item.source_name,
                source_url=item.source_url,
                post_id=item.post_id,
            )
            results.append(
                DiscoverItemOut(
                    post_id=item.post_id,
                    source_name=item.source_name,
                    source_url=item.source_url,
                    download_url=item.download_url,
                    title=item.title,
                    media_type=item.media_type,
                    preview_url=item.preview_url,
                    author=item.author,
                    tags=item.tags,
                    posted_at=item.posted_at,
                    width=item.width,
                    height=item.height,
                    duration=item.duration,
                    already_cataloged=existing is not None,
                )
            )

    return DiscoverSearchResponse(query=payload.query, results=results, errors=errors)


@router.post("/discover/download", response_model=JobLogOut, status_code=status.HTTP_202_ACCEPTED)
def discover_download(
    payload: DiscoverDownloadRequest,
    background_tasks: BackgroundTasks,
    registry: AdapterRegistry = Depends(_get_registry),
    sync_service: SyncService = Depends(_get_sync_service),
) -> JobLogOut:
    if not registry.has(payload.adapter_name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown adapter '{payload.adapter_name}'.",
        )

    if payload.sync:
        job = sync_service.run_manual_download(
            adapter_name=payload.adapter_name,
            target_url_or_query=payload.target_url_or_query,
            subject_id=payload.subject_id,
            subject_name=payload.subject_name,
            extra_tags=payload.tags,
            limit=payload.limit,
        )
        return _serialize_job_log(job)

    pending = sync_service.create_pending_job(
        job_type="manual_download",
        adapter_name=payload.adapter_name,
        target=payload.target_url_or_query,
    )
    background_tasks.add_task(
        sync_service.run_manual_download,
        adapter_name=payload.adapter_name,
        target_url_or_query=payload.target_url_or_query,
        subject_id=payload.subject_id,
        subject_name=payload.subject_name,
        extra_tags=payload.tags,
        limit=payload.limit,
        job_log_id=pending.id,
    )
    return _serialize_job_log(pending)


# ---------------------------------------------------------------------------
# Subscriptions & Manual "Run Now"
# ---------------------------------------------------------------------------


@router.get("/subscriptions", response_model=list[SubscriptionOut])
def list_subscriptions(
    session: Session = Depends(get_session),
    sync_service: SyncService = Depends(_get_sync_service),
) -> list[SubscriptionOut]:
    subs = session.exec(
        select(Subscription)
        .options(selectinload(Subscription.subject))
        .order_by(desc(Subscription.created_at))
    ).all()
    return [_serialize_subscription(session, sub, sync_service) for sub in subs]


@router.post("/subscriptions", response_model=SubscriptionOut, status_code=status.HTTP_201_CREATED)
def create_subscription(
    payload: SubscriptionCreate,
    session: Session = Depends(get_session),
    registry: AdapterRegistry = Depends(_get_registry),
    processor: MediaProcessor = Depends(_get_processor),
    sync_service: SyncService = Depends(_get_sync_service),
) -> SubscriptionOut:
    if not registry.has(payload.adapter_name):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown adapter '{payload.adapter_name}'.",
        )

    subject_id = payload.subject_id
    if subject_id is not None:
        if session.get(Subject, subject_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
    elif payload.subject_name and payload.subject_name.strip():
        subject = processor.get_or_create_subject(session, payload.subject_name)
        subject_id = subject.id

    sub = Subscription(
        subject_id=subject_id,
        adapter_name=payload.adapter_name,
        target_url_or_query=payload.target_url_or_query.strip(),
        interval_minutes=payload.interval_minutes,
        active=payload.active,
    )
    session.add(sub)
    session.commit()
    session.refresh(sub)
    return _serialize_subscription(session, sub, sync_service)


@router.patch("/subscriptions/{subscription_id}", response_model=SubscriptionOut)
def update_subscription(
    subscription_id: int,
    payload: SubscriptionUpdate,
    session: Session = Depends(get_session),
    registry: AdapterRegistry = Depends(_get_registry),
    processor: MediaProcessor = Depends(_get_processor),
    sync_service: SyncService = Depends(_get_sync_service),
) -> SubscriptionOut:
    sub = session.get(Subscription, subscription_id)
    if sub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")

    if payload.adapter_name is not None:
        if not registry.has(payload.adapter_name):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown adapter '{payload.adapter_name}'.",
            )
        sub.adapter_name = payload.adapter_name

    if payload.target_url_or_query is not None:
        sub.target_url_or_query = payload.target_url_or_query.strip()

    if payload.interval_minutes is not None:
        sub.interval_minutes = payload.interval_minutes

    if payload.active is not None:
        sub.active = payload.active

    if payload.clear_subject:
        sub.subject_id = None
    elif payload.subject_id is not None:
        if session.get(Subject, payload.subject_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subject not found")
        sub.subject_id = payload.subject_id
    elif payload.subject_name and payload.subject_name.strip():
        subj = processor.get_or_create_subject(session, payload.subject_name)
        sub.subject_id = subj.id

    session.add(sub)
    session.commit()
    session.refresh(sub)
    return _serialize_subscription(session, sub, sync_service)


@router.delete("/subscriptions/{subscription_id}")
def delete_subscription(
    subscription_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    sub = session.get(Subscription, subscription_id)
    if sub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    session.delete(sub)
    session.commit()
    return {"deleted": True, "id": subscription_id}


@router.post(
    "/subscriptions/{subscription_id}/run",
    response_model=JobLogOut,
    status_code=status.HTTP_202_ACCEPTED,
)
def run_subscription_now(
    subscription_id: int,
    background_tasks: BackgroundTasks,
    sync: bool = Query(default=False, description="Run synchronously before returning"),
    force_full: bool = Query(default=False, description="Ignore last_checked_at filter"),
    session: Session = Depends(get_session),
    sync_service: SyncService = Depends(_get_sync_service),
) -> JobLogOut:
    sub = session.get(Subscription, subscription_id)
    if sub is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")

    if sync_service.is_subscription_running(subscription_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Subscription sync is already running.",
        )

    if sync:
        job = sync_service.run_subscription_sync(subscription_id, force_full=force_full)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
        return _serialize_job_log(job)

    pending = sync_service.create_pending_job(
        job_type="subscription_sync",
        adapter_name=sub.adapter_name,
        target=sub.target_url_or_query,
        subscription_id=sub.id,
    )
    background_tasks.add_task(
        sync_service.run_subscription_sync,
        subscription_id,
        job_log_id=pending.id,
        force_full=force_full,
    )
    return _serialize_job_log(pending)


# ---------------------------------------------------------------------------
# Job Logs
# ---------------------------------------------------------------------------


@router.get("/logs", response_model=list[JobLogOut])
def list_job_logs(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    subscription_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
) -> list[JobLogOut]:
    stmt = select(JobLog).order_by(desc(JobLog.started_at), desc(JobLog.id)).limit(limit)
    if status_filter:
        stmt = stmt.where(JobLog.status == status_filter)
    if subscription_id is not None:
        stmt = stmt.where(JobLog.subscription_id == subscription_id)
    logs = session.exec(stmt).all()
    return [_serialize_job_log(log) for log in logs]


@router.delete("/logs")
def clear_finished_logs(session: Session = Depends(get_session)) -> dict[str, int]:
    finished = session.exec(select(JobLog).where(JobLog.status != "running")).all()
    count = len(finished)
    for row in finished:
        session.delete(row)
    session.commit()
    return {"deleted": count}
