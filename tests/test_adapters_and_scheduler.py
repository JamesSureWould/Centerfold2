"""Tests for adapter registry, CLI wrapper parsing/error safety, and APScheduler polling."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlmodel import Session, select

from app.adapters.base import AdapterError, DownloadedMedia, SearchResult, SourceAdapter
from app.adapters.gallery_dl_adapter import GalleryDlAdapter
from app.adapters.registry import AdapterRegistry
from app.adapters.yt_dlp_adapter import YtDlpAdapter
from app.config import Settings
from app.models import JobLog, MediaItem, Subscription, utcnow
from app.services.media_processor import MediaProcessor
from app.services.scheduler import AutoWatcherScheduler, SyncService


def test_registry_discovery_and_plug_and_play_registration(test_settings: Settings) -> None:
    registry = AdapterRegistry.from_settings(test_settings)
    assert "gallery_dl" in registry.names()
    assert "yt_dlp" in registry.names()
    assert "mock" in registry.names()

    class CustomSiteAdapter(SourceAdapter):
        name = "custom_test"
        display_name = "Custom Test"
        description = "Dynamic test adapter"

        def search(self, query: str, limit: int = 20) -> list[SearchResult]:
            return []

        def fetch_updates(self, target_url_or_query, dest_dir, since=None, limit=20):
            return []

    registry.register(CustomSiteAdapter())
    assert registry.has("custom_test")
    assert registry.get("custom_test").display_name == "Custom Test"


def test_gallery_dl_adapter_search_timeout_and_rate_limit_handling() -> None:
    adapter = GalleryDlAdapter(timeout_seconds=10, rate_limit_seconds=0.0)

    sample_json = json.dumps(
        [
            [2, {"category": "danbooru", "artist": "jane_art"}],
            [
                3,
                "https://cdn.example.invalid/files/12345.jpg",
                {
                    "id": 12345,
                    "post_url": "https://example.invalid/posts/12345",
                    "tags": ["sky", "clouds"],
                    "date": "2026-01-15 12:30:00",
                    "title": "Cloud Study",
                },
            ],
        ]
    )
    fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout=sample_json, stderr="")

    with patch("subprocess.run", return_value=fake_proc):
        results = adapter.search("https://example.invalid/jane_art", limit=5)

    assert len(results) == 1
    assert results[0].post_id == "12345"
    assert results[0].source_url == "https://example.invalid/posts/12345"
    assert results[0].author == "jane_art"
    assert "sky" in results[0].tags
    assert "clouds" in results[0].tags

    # Timeout handling
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="gallery-dl", timeout=10)):
        with pytest.raises(AdapterError) as exc_info:
            adapter.search("https://example.invalid/slow")
    assert exc_info.value.timed_out is True

    # Rate limit detection (HTTP 429)
    rate_proc = subprocess.CompletedProcess(
        args=[], returncode=1, stdout="", stderr="HttpError: 429 Too Many Requests"
    )
    with patch("subprocess.run", return_value=rate_proc):
        with pytest.raises(AdapterError) as exc_info:
            adapter.search("https://example.invalid/limited")
    assert exc_info.value.rate_limited is True


def test_yt_dlp_adapter_search_parsing() -> None:
    adapter = YtDlpAdapter(timeout_seconds=15, rate_limit_seconds=0.0)
    payload = {
        "entries": [
            {
                "id": "abc123xyz",
                "title": "Demo Animation Reel",
                "webpage_url": "https://example.invalid/watch?v=abc123xyz",
                "uploader": "PixelStudio",
                "tags": ["Animation", "2D Reel"],
                "upload_date": "20260301",
                "duration": 18.5,
                "width": 1280,
                "height": 720,
            }
        ]
    }
    fake_proc = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=json.dumps(payload), stderr=""
    )
    with patch("subprocess.run", return_value=fake_proc):
        results = adapter.search("animation reel", limit=5)

    assert len(results) == 1
    assert results[0].post_id == "abc123xyz"
    assert results[0].media_type == "video"
    assert results[0].duration == 18.5
    assert "2d_reel" in results[0].tags


def test_adapters_load_optional_config_dir_files(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    gdl_conf = cfg_dir / "gallery-dl.conf"
    ytdlp_conf = cfg_dir / "yt-dlp.conf"
    cookies = cfg_dir / "cookies.txt"
    gdl_conf.write_text("{}", encoding="utf-8")
    ytdlp_conf.write_text("--no-mtime\n", encoding="utf-8")
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    gdl = GalleryDlAdapter(rate_limit_seconds=0.0, config_dir=cfg_dir)
    assert "--config" in gdl._config_args()
    assert str(gdl_conf) in gdl._config_args()
    assert "--cookies" in gdl._config_args()
    assert str(cookies) in gdl._config_args()

    ytdlp = YtDlpAdapter(rate_limit_seconds=0.0, config_dir=cfg_dir)
    assert "--config-locations" in ytdlp._config_args()
    assert str(ytdlp_conf) in ytdlp._config_args()
    assert "--cookies" in ytdlp._config_args()
    assert str(cookies) in ytdlp._config_args()


def test_scheduler_polling_and_deduplication_on_resync(
    app_instance,
    db_session: Session,
    test_settings: Settings,
) -> None:
    processor: MediaProcessor = app_instance.state.processor
    sync_service: SyncService = app_instance.state.sync_service
    scheduler = AutoWatcherScheduler(sync_service=sync_service, settings=test_settings)

    subject = processor.get_or_create_subject(db_session, "Cyber Artist")
    active_sub = Subscription(
        subject_id=subject.id,
        adapter_name="mock",
        target_url_or_query="cyberpunk_city",
        interval_minutes=30,
        active=True,
    )
    paused_sub = Subscription(
        subject_id=subject.id,
        adapter_name="mock",
        target_url_or_query="paused_feed",
        interval_minutes=5,
        active=False,
    )
    db_session.add(active_sub)
    db_session.add(paused_sub)
    db_session.commit()
    db_session.refresh(active_sub)

    # First poll should run only the active due subscription
    ran = scheduler.poll_due_subscriptions()
    assert ran == 1

    db_session.expire_all()
    items = db_session.exec(select(MediaItem)).all()
    assert len(items) >= 2
    assert all(i.subject_id == subject.id for i in items)

    logs = db_session.exec(select(JobLog)).all()
    assert len(logs) == 1
    assert logs[0].status == "success"
    assert logs[0].items_downloaded == len(items)
    assert logs[0].items_skipped == 0

    # Immediate second poll should run 0 because interval_minutes hasn't elapsed
    assert scheduler.poll_due_subscriptions() == 0

    # Force a full re-sync of the same subscription -> all items should be skipped as duplicates
    resync_job = sync_service.run_subscription_sync(active_sub.id, force_full=True)
    assert resync_job is not None
    assert resync_job.status == "success"
    assert resync_job.items_downloaded == 0
    assert resync_job.items_skipped == len(items)

    # Backdate last_checked_at beyond interval_minutes -> scheduler picks it up again
    sub_fresh = db_session.get(Subscription, active_sub.id)
    sub_fresh.last_checked_at = utcnow() - timedelta(minutes=45)
    db_session.add(sub_fresh)
    db_session.commit()

    assert scheduler.poll_due_subscriptions() == 1
