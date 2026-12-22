"""APScheduler background auto-watcher and download/sync execution service."""

from __future__ import annotations

import logging
import shutil
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import Engine
from sqlmodel import Session, select

from app.adapters.base import AdapterError
from app.adapters.registry import AdapterRegistry, get_registry
from app.config import Settings, get_settings
from app.database import get_engine
from app.models import JobLog, Subscription, ensure_utc_naive, utcnow
from app.services.media_processor import MediaProcessor

logger = logging.getLogger(__name__)


class SyncService:
    """Executes subscription syncs and manual download jobs with structured JobLog tracking."""

    def __init__(
        self,
        *,
        engine: Optional[Engine] = None,
        settings: Optional[Settings] = None,
        registry: Optional[AdapterRegistry] = None,
        processor: Optional[MediaProcessor] = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._registry = registry
        self._processor = processor
        self._lock = threading.Lock()
        self._active_subscriptions: set[int] = set()

    @property
    def engine(self) -> Engine:
        return self._engine or get_engine()

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    @property
    def registry(self) -> AdapterRegistry:
        return self._registry or get_registry()

    @property
    def processor(self) -> MediaProcessor:
        return self._processor or MediaProcessor(self.settings)

    def is_subscription_running(self, subscription_id: int) -> bool:
        with self._lock:
            return subscription_id in self._active_subscriptions

    def create_pending_job(
        self,
        *,
        job_type: str,
        adapter_name: str,
        target: str,
        subscription_id: Optional[int] = None,
    ) -> JobLog:
        """Create and persist an initial 'running' JobLog row."""
        with Session(self.engine) as session:
            job = JobLog(
                subscription_id=subscription_id,
                job_type=job_type,
                adapter_name=adapter_name,
                target=target,
                status="running",
                started_at=utcnow(),
                message="Job queued...",
            )
            session.add(job)
            session.commit()
            session.refresh(job)
            return job

    def run_subscription_sync(
        self,
        subscription_id: int,
        *,
        job_log_id: Optional[int] = None,
        force_full: bool = False,
    ) -> Optional[JobLog]:
        """Poll a subscription once, ingesting any new media and updating JobLog."""
        with self._lock:
            if subscription_id in self._active_subscriptions:
                logger.info("Subscription %s is already syncing; skipping duplicate run.", subscription_id)
                if job_log_id is not None:
                    with Session(self.engine) as session:
                        existing_job = session.get(JobLog, job_log_id)
                        if existing_job:
                            existing_job.status = "error"
                            existing_job.message = "Subscription is already syncing."
                            existing_job.finished_at = utcnow()
                            session.add(existing_job)
                            session.commit()
                            session.refresh(existing_job)
                            return existing_job
                return None
            self._active_subscriptions.add(subscription_id)

        try:
            with Session(self.engine) as session:
                sub = session.get(Subscription, subscription_id)
                if sub is None:
                    return None

                if job_log_id is not None:
                    job = session.get(JobLog, job_log_id)
                else:
                    job = None

                if job is None:
                    job = JobLog(
                        subscription_id=sub.id,
                        job_type="subscription_sync",
                        adapter_name=sub.adapter_name,
                        target=sub.target_url_or_query,
                        status="running",
                        started_at=utcnow(),
                    )
                    session.add(job)
                    session.commit()
                    session.refresh(job)

                since = None if force_full else ensure_utc_naive(sub.last_checked_at)
                adapter_name = sub.adapter_name
                target = sub.target_url_or_query
                subject_id = sub.subject_id
                job_id = job.id

            return self._execute_download_job(
                job_id=job_id,
                adapter_name=adapter_name,
                target=target,
                subject_id=subject_id,
                extra_tags=[],
                since=since,
                limit=self.settings.max_downloads_per_sync,
                subscription_id=subscription_id,
            )
        finally:
            with self._lock:
                self._active_subscriptions.discard(subscription_id)

    def run_manual_download(
        self,
        *,
        adapter_name: str,
        target_url_or_query: str,
        subject_id: Optional[int] = None,
        subject_name: Optional[str] = None,
        extra_tags: Optional[list[str]] = None,
        limit: Optional[int] = None,
        job_log_id: Optional[int] = None,
        job_type: str = "manual_download",
    ) -> JobLog:
        """Download media on demand from an adapter and record results in JobLog."""
        resolved_subject_id = subject_id
        with Session(self.engine) as session:
            if resolved_subject_id is None and subject_name and subject_name.strip():
                subject = self.processor.get_or_create_subject(session, subject_name)
                resolved_subject_id = subject.id

            job = session.get(JobLog, job_log_id) if job_log_id is not None else None
            if job is None:
                job = JobLog(
                    job_type=job_type,
                    adapter_name=adapter_name,
                    target=target_url_or_query,
                    status="running",
                    started_at=utcnow(),
                )
                session.add(job)
                session.commit()
                session.refresh(job)
            job_id = job.id

        return self._execute_download_job(
            job_id=job_id,
            adapter_name=adapter_name,
            target=target_url_or_query,
            subject_id=resolved_subject_id,
            extra_tags=extra_tags or [],
            since=None,
            limit=limit or self.settings.max_downloads_per_sync,
            subscription_id=None,
        )

    def _execute_download_job(
        self,
        *,
        job_id: int,
        adapter_name: str,
        target: str,
        subject_id: Optional[int],
        extra_tags: list[str],
        since,
        limit: int,
        subscription_id: Optional[int],
    ) -> JobLog:
        staging_root = self.settings.staging_dir
        staging_root.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix=f"job_{job_id}_", dir=staging_root))

        items_found = 0
        items_downloaded = 0
        items_skipped = 0
        errors: list[str] = []
        status = "success"
        message = ""

        try:
            adapter = self.registry.get(adapter_name)
            if not adapter.is_available():
                raise AdapterError(
                    f"Adapter '{adapter_name}' binary is not available on this host.",
                    adapter_name=adapter_name,
                )

            downloaded_items = adapter.fetch_updates(
                target,
                dest_dir=temp_dir,
                since=since,
                limit=limit,
            )
            items_found = len(downloaded_items)

            with Session(self.engine) as session:
                for dl in downloaded_items:
                    try:
                        res = self.processor.ingest_media(
                            session,
                            dl,
                            subject_id=subject_id,
                            extra_tags=extra_tags,
                        )
                        if res.created:
                            items_downloaded += 1
                        else:
                            items_skipped += 1
                    except Exception as exc:
                        logger.exception("Failed ingesting %s", dl.local_path)
                        errors.append(f"{dl.local_path.name}: {exc}")

            if errors and items_downloaded > 0:
                status = "partial"
                message = (
                    f"Imported {items_downloaded}, skipped {items_skipped} duplicate(s), "
                    f"{len(errors)} error(s): {'; '.join(errors[:3])}"
                )
            elif errors and items_downloaded == 0:
                status = "error"
                message = "; ".join(errors[:3])
            else:
                status = "success"
                message = (
                    f"Found {items_found}, downloaded {items_downloaded} new item(s), "
                    f"skipped {items_skipped} duplicate(s)."
                )

            if subscription_id is not None and status in {"success", "partial"}:
                with Session(self.engine) as session:
                    sub = session.get(Subscription, subscription_id)
                    if sub is not None:
                        sub.last_checked_at = utcnow()
                        session.add(sub)
                        session.commit()

        except (KeyError, AdapterError) as exc:
            status = "error"
            message = str(exc)
            logger.warning("Job %s (%s) failed: %s", job_id, adapter_name, message)
        except Exception as exc:
            status = "error"
            message = f"Unexpected error: {exc}"
            logger.exception("Job %s (%s) crashed", job_id, adapter_name)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        with Session(self.engine) as session:
            job = session.get(JobLog, job_id)
            if job is None:
                job = JobLog(
                    subscription_id=subscription_id,
                    adapter_name=adapter_name,
                    target=target,
                )
            job.status = status
            job.items_found = items_found
            job.items_downloaded = items_downloaded
            job.items_skipped = items_skipped
            job.message = message[:2000] if message else None
            job.finished_at = utcnow()
            session.add(job)
            session.commit()
            session.refresh(job)
            return job


class AutoWatcherScheduler:
    """APScheduler worker polling active subscriptions on their configured intervals."""

    def __init__(self, sync_service: SyncService, settings: Optional[Settings] = None) -> None:
        self.sync_service = sync_service
        self.settings = settings or get_settings()
        self._scheduler = BackgroundScheduler(daemon=True)
        self._started = False

    def poll_due_subscriptions(self) -> int:
        """Check all active subscriptions and run syncs for any whose interval elapsed."""
        now = utcnow()
        due_ids: list[int] = []

        with Session(self.sync_service.engine) as session:
            active_subs = session.exec(
                select(Subscription).where(Subscription.active.is_(True))
            ).all()
            for sub in active_subs:
                if sub.id is None:
                    continue
                if sub.last_checked_at is None:
                    due_ids.append(sub.id)
                else:
                    next_due = ensure_utc_naive(sub.last_checked_at) + timedelta(
                        minutes=max(1, sub.interval_minutes)
                    )
                    if now >= next_due:
                        due_ids.append(sub.id)

        ran = 0
        for sub_id in due_ids:
            if not self.sync_service.is_subscription_running(sub_id):
                self.sync_service.run_subscription_sync(sub_id)
                ran += 1
        return ran

    def start(self) -> None:
        if self._started or not self.settings.scheduler_enabled:
            return
        self._scheduler.add_job(
            self.poll_due_subscriptions,
            trigger="interval",
            seconds=max(5, self.settings.poll_tick_seconds),
            id="subscription_auto_watcher",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()
        self._started = True
        logger.info(
            "AutoWatcherScheduler started (tick every %ss).",
            self.settings.poll_tick_seconds,
        )

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False
            logger.info("AutoWatcherScheduler stopped.")
