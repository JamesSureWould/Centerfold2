"""Tests for SQLite schema creation, image/video thumbnailing, deduplication, and deletion."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import inspect, text
from sqlmodel import Session, select

from app.adapters.base import DownloadedMedia
from app.adapters.mock_adapter import generate_sample_image, generate_sample_video
from app.config import Settings
from app.models import MediaItem, MediaTag, Tag
from app.services.media_processor import MediaProcessor


def test_database_tables_and_sqlite_pragmas(app_instance, test_settings: Settings) -> None:
    assert test_settings.db_path == test_settings.config_dir / "db" / "catalog.db"
    assert test_settings.db_path.exists()
    assert test_settings.staging_dir == test_settings.downloads_dir
    assert test_settings.downloads_dir.is_dir()

    inspector = inspect(app_instance.state.engine)
    table_names = set(inspector.get_table_names())
    expected = {
        "subjects",
        "media_items",
        "tags",
        "media_tags",
        "subscriptions",
        "job_logs",
    }
    assert expected.issubset(table_names)

    with app_instance.state.engine.connect() as conn:
        fk_enabled = conn.execute(text("PRAGMA foreign_keys")).scalar()
        journal_mode = conn.execute(text("PRAGMA journal_mode")).scalar()
    assert fk_enabled == 1
    assert str(journal_mode).lower() == "wal"


def test_image_ingest_thumbnail_and_two_tier_deduplication(
    db_session: Session,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    processor = MediaProcessor(test_settings)
    subject = processor.get_or_create_subject(db_session, "Elena Vance")

    # 1. Ingest a new synthetic image
    img1 = generate_sample_image(tmp_path / "img1.png", seed="alpha_01", width=800, height=600)
    dl1 = DownloadedMedia(
        local_path=img1,
        source_name="mock",
        source_url="https://mock.local/post/alpha_01",
        post_id="alpha_01",
        title="Alpha Portrait",
        media_type="image",
        tags=["Portrait", "Digital Art", "portrait"],
    )
    res1 = processor.ingest_media(db_session, dl1, subject_id=subject.id, extra_tags=["featured"])
    assert res1.created is True
    assert res1.duplicate is False
    assert res1.item.width == 800
    assert res1.item.height == 600
    assert res1.item.subject_id == subject.id
    assert not img1.exists()  # moved out of staging

    orig_file = test_settings.media_dir / res1.item.file_path
    thumb_file = test_settings.media_dir / res1.item.thumb_path
    assert orig_file.exists()
    assert thumb_file.exists()
    with Image.open(thumb_file) as thumb:
        assert thumb.format == "WEBP"
        assert max(thumb.size) <= 480

    # Verify normalized deduplicated tags
    db_session.refresh(res1.item)
    tag_names = sorted(t.name for t in res1.item.tags)
    assert tag_names == ["digital_art", "featured", "portrait"]

    # 2. Tier-1 duplicate by source_url (even with different content bytes)
    img_diff = generate_sample_image(tmp_path / "img_diff.png", seed="different_pixels")
    dl_dup_url = DownloadedMedia(
        local_path=img_diff,
        source_name="mock",
        source_url="https://mock.local/post/alpha_01",
        post_id="different_id",
        media_type="image",
    )
    res_dup_url = processor.ingest_media(db_session, dl_dup_url)
    assert res_dup_url.created is False
    assert res_dup_url.duplicate is True
    assert res_dup_url.duplicate_reason == "source_url"
    assert res_dup_url.item.id == res1.item.id
    assert not img_diff.exists()  # staged duplicate cleaned up

    # 3. Tier-1 duplicate by (source_name, post_id)
    img_diff2 = generate_sample_image(tmp_path / "img_diff2.png", seed="another_seed")
    dl_dup_post = DownloadedMedia(
        local_path=img_diff2,
        source_name="mock",
        source_url="https://mock.local/mirror/alpha_01",
        post_id="alpha_01",
        media_type="image",
    )
    res_dup_post = processor.ingest_media(db_session, dl_dup_post)
    assert res_dup_post.created is False
    assert res_dup_post.duplicate is True
    assert res_dup_post.duplicate_reason == "post_id"

    # 4. Tier-2 duplicate by identical SHA-256 content hash under a new URL & post_id
    img_same_bytes = generate_sample_image(
        tmp_path / "img_copy.png", seed="alpha_01", width=800, height=600
    )
    dl_dup_hash = DownloadedMedia(
        local_path=img_same_bytes,
        source_name="mock",
        source_url="https://mock.local/repost/999",
        post_id="repost_999",
        media_type="image",
    )
    res_dup_hash = processor.ingest_media(db_session, dl_dup_hash)
    assert res_dup_hash.created is False
    assert res_dup_hash.duplicate is True
    assert res_dup_hash.duplicate_reason == "sha256_hash"
    assert res_dup_hash.item.id == res1.item.id

    # 5. Deletion removes both DB record, tag links, and disk files
    item_id = res1.item.id
    processor.delete_media_item(db_session, res1.item)
    assert db_session.get(MediaItem, item_id) is None
    assert not orig_file.exists()
    assert not thumb_file.exists()
    remaining_links = db_session.exec(
        select(MediaTag).where(MediaTag.media_item_id == item_id)
    ).all()
    assert remaining_links == []
    # Tag catalog rows remain intact
    assert len(db_session.exec(select(Tag)).all()) == 3


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg binary not available")
def test_video_ingest_metadata_and_thumbnail(
    db_session: Session,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    processor = MediaProcessor(test_settings)
    vid_path = generate_sample_video(
        tmp_path / "sample_clip.mp4",
        seed="motion_01",
        width=320,
        height=240,
        duration_seconds=1.5,
    )
    dl = DownloadedMedia(
        local_path=vid_path,
        source_name="mock",
        source_url="https://mock.local/video/motion_01",
        post_id="motion_01",
        title="Short Motion Clip",
        media_type="video",
        tags=["clip", "loop"],
    )
    res = processor.ingest_media(db_session, dl)
    assert res.created is True
    assert res.item.media_type == "video"
    assert res.item.width == 320
    assert res.item.height == 240
    assert res.item.duration is not None and res.item.duration >= 1.0
    assert res.item.thumb_path is not None

    thumb_abs = test_settings.media_dir / res.item.thumb_path
    assert thumb_abs.exists()
    with Image.open(thumb_abs) as thumb:
        assert thumb.format == "WEBP"
        assert thumb.size[0] <= 480
