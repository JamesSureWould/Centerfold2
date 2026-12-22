"""Tests for the booru-style search query parser and SQLModel filtering."""

from __future__ import annotations

from pathlib import Path

from sqlmodel import Session, select

from app.adapters.base import DownloadedMedia
from app.adapters.mock_adapter import generate_sample_image
from app.config import Settings
from app.models import MediaItem
from app.services.media_processor import MediaProcessor
from app.services.search_parser import apply_booru_query, parse_booru_query


def test_parse_booru_query_syntax() -> None:
    parsed = parse_booru_query(
        '"Studio Ghibli" +landscape -sketch type:image source:gallery_dl subject:miyazaki'
    )
    assert parsed.terms == ["studio ghibli"]
    assert parsed.include_tags == ["landscape"]
    assert parsed.exclude_tags == ["sketch"]
    assert parsed.media_types == ["image"]
    assert parsed.sources == ["gallery_dl"]
    assert parsed.subjects == ["miyazaki"]


def test_parse_booru_query_aliases_and_unclosed_quotes() -> None:
    parsed = parse_booru_query('alice +Night_Sky -blurry type:vid source:YT_DLP "unclosed')
    assert "night_sky" in parsed.include_tags
    assert "blurry" in parsed.exclude_tags
    assert parsed.media_types == ["video"]
    assert parsed.sources == ["yt_dlp"]
    assert "alice" in parsed.terms


def test_apply_booru_query_filtering(
    db_session: Session,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    processor = MediaProcessor(test_settings)
    alice = processor.get_or_create_subject(db_session, "Alice Vance")
    bob = processor.get_or_create_subject(db_session, "Bob Chen")

    items_spec = [
        ("a1", alice.id, "mock", "image", ["portrait", "sunset"], "Sunset Portrait"),
        ("a2", alice.id, "gallery_dl", "image", ["portrait", "sketch"], "Quick Sketch"),
        ("a3", alice.id, "yt_dlp", "video", ["portrait", "timelapse"], "Drawing Timelapse"),
        ("b1", bob.id, "mock", "image", ["landscape", "sunset"], "Mountain Sunset"),
    ]

    for pid, subj_id, src, mtype, tags, title in items_spec:
        file_path = generate_sample_image(tmp_path / f"{pid}.png", seed=f"search_{pid}")
        dl = DownloadedMedia(
            local_path=file_path,
            source_name=src,
            source_url=f"https://example.local/{src}/{pid}",
            post_id=pid,
            title=title,
            media_type=mtype,
            tags=tags,
        )
        processor.ingest_media(db_session, dl, subject_id=subj_id)

    def run_query(q: str) -> list[str]:
        stmt = apply_booru_query(select(MediaItem), parse_booru_query(q))
        return sorted(item.post_id or "" for item in db_session.exec(stmt).all())

    assert run_query("alice") == ["a1", "a2", "a3"]
    assert run_query("alice +portrait -sketch") == ["a1", "a3"]
    assert run_query("alice +portrait -sketch type:image") == ["a1"]
    assert run_query("type:video source:yt_dlp") == ["a3"]
    assert run_query("+sunset source:mock") == ["a1", "b1"]
    assert run_query('subject:"Bob Chen" +landscape') == ["b1"]
    assert run_query("+portrait -sunset -timelapse") == ["a2"]
