"""Media ingestion, two-tier deduplication, metadata probing, and thumbnail generation."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image, ImageOps
from sqlmodel import Session, select

from app.adapters.base import DownloadedMedia, detect_media_type_from_path
from app.config import Settings, get_settings
from app.models import (
    MediaItem,
    MediaTag,
    Subject,
    Tag,
    ensure_utc_naive,
    normalize_tag,
    slugify,
    utcnow,
)

logger = logging.getLogger(__name__)

THUMB_MAX_SIZE = (480, 480)


@dataclass
class IngestResult:
    """Outcome of attempting to ingest a single downloaded media file."""

    created: bool
    duplicate: bool
    item: MediaItem
    duplicate_reason: Optional[str] = None


def compute_sha256(file_path: Path) -> str:
    """Compute hex SHA-256 hash of a file without loading it completely into memory."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def probe_video_metadata(file_path: Path) -> tuple[Optional[int], Optional[int], Optional[float]]:
    """Extract (width, height, duration) from a video using ffprobe."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return None, None, None

    cmd = [
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if proc.returncode != 0 or not proc.stdout:
            return None, None, None
        data = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None, None, None

    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None

    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            if isinstance(stream.get("width"), int):
                width = stream["width"]
            if isinstance(stream.get("height"), int):
                height = stream["height"]
            raw_dur = stream.get("duration")
            if raw_dur is not None:
                try:
                    duration = float(raw_dur)
                except (ValueError, TypeError):
                    pass
            break

    if duration is None:
        raw_fmt_dur = (data.get("format") or {}).get("duration")
        if raw_fmt_dur is not None:
            try:
                duration = float(raw_fmt_dur)
            except (ValueError, TypeError):
                pass

    return width, height, duration


def generate_image_thumbnail(
    src_path: Path,
    dest_path: Path,
    max_size: tuple[int, int] = THUMB_MAX_SIZE,
) -> tuple[int, int]:
    """Generate a WebP thumbnail via Pillow and return original (width, height)."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src_path) as img:
        transposed = ImageOps.exif_transpose(img)
        orig_width, orig_height = transposed.size
        thumb = transposed.copy()
        if thumb.mode not in ("RGB", "RGBA"):
            thumb = thumb.convert("RGBA" if "transparency" in thumb.info else "RGB")
        thumb.thumbnail(max_size, Image.Resampling.LANCZOS)
        thumb.save(dest_path, format="WEBP", quality=82, method=4)
        return orig_width, orig_height


def generate_video_thumbnail(
    src_path: Path,
    dest_path: Path,
    duration: Optional[float] = None,
    max_size: tuple[int, int] = THUMB_MAX_SIZE,
) -> bool:
    """Extract a representative video frame via ffmpeg and save a WebP thumbnail via Pillow."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        logger.warning("ffmpeg not installed; cannot generate thumbnail for %s", src_path.name)
        return False

    seek_seconds = 0.0
    if duration and duration > 0.6:
        seek_seconds = min(max(duration * 0.15, 0.25), 3.0)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="thumb_frame_") as tmp_dir:
        frame_path = Path(tmp_dir) / "frame.png"

        def _extract(seek: Optional[float]) -> bool:
            cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
            if seek is not None and seek > 0:
                cmd.extend(["-ss", f"{seek:.2f}"])
            cmd.extend(["-i", str(src_path), "-frames:v", "1", str(frame_path)])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                return proc.returncode == 0 and frame_path.exists() and frame_path.stat().st_size > 0
            except (subprocess.TimeoutExpired, OSError):
                return False

        ok = _extract(seek_seconds if seek_seconds > 0 else None)
        if not ok and seek_seconds > 0:
            ok = _extract(None)

        if not ok:
            return False

        generate_image_thumbnail(frame_path, dest_path, max_size=max_size)
        return True


class MediaProcessor:
    """Handles deduplication, permanent storage layout, thumbnailing, and DB cataloging."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.settings.ensure_directories()

    @staticmethod
    def find_duplicate(
        session: Session,
        *,
        source_name: str,
        source_url: Optional[str] = None,
        post_id: Optional[str] = None,
        sha256_hash: Optional[str] = None,
    ) -> tuple[Optional[MediaItem], Optional[str]]:
        """Check for an existing MediaItem by source_url, (source_name, post_id), or sha256."""
        if source_url:
            existing = session.exec(
                select(MediaItem).where(MediaItem.source_url == source_url)
            ).first()
            if existing is not None:
                return existing, "source_url"

        if post_id and source_name:
            existing = session.exec(
                select(MediaItem).where(
                    MediaItem.source_name == source_name,
                    MediaItem.post_id == post_id,
                )
            ).first()
            if existing is not None:
                return existing, "post_id"

        if sha256_hash:
            existing = session.exec(
                select(MediaItem).where(MediaItem.sha256_hash == sha256_hash)
            ).first()
            if existing is not None:
                return existing, "sha256_hash"

        return None, None

    @staticmethod
    def get_or_create_subject(
        session: Session,
        name: str,
        description: Optional[str] = None,
    ) -> Subject:
        cleaned = name.strip()
        slug = slugify(cleaned)
        existing = session.exec(
            select(Subject).where((Subject.slug == slug) | (Subject.name == cleaned))
        ).first()
        if existing is not None:
            return existing

        subject = Subject(name=cleaned, slug=slug, description=description)
        session.add(subject)
        session.commit()
        session.refresh(subject)
        return subject

    @staticmethod
    def get_or_create_tags(session: Session, tag_names: Iterable[str]) -> list[Tag]:
        normalized_unique: list[str] = []
        seen: set[str] = set()
        for raw in tag_names:
            norm = normalize_tag(raw)
            if norm and norm not in seen:
                seen.add(norm)
                normalized_unique.append(norm)

        if not normalized_unique:
            return []

        existing_tags = session.exec(
            select(Tag).where(Tag.name.in_(normalized_unique))
        ).all()
        by_name = {t.name: t for t in existing_tags}

        created_any = False
        for name in normalized_unique:
            if name not in by_name:
                tag = Tag(name=name)
                session.add(tag)
                by_name[name] = tag
                created_any = True

        if created_any:
            session.flush()

        return [by_name[name] for name in normalized_unique]

    def ingest_media(
        self,
        session: Session,
        downloaded: DownloadedMedia,
        *,
        subject_id: Optional[int] = None,
        extra_tags: Optional[Iterable[str]] = None,
    ) -> IngestResult:
        """Deduplicate, store, thumbnail, and catalog a downloaded media file."""
        src_path = Path(downloaded.local_path)
        if not src_path.exists() or not src_path.is_file():
            raise FileNotFoundError(f"Downloaded file not found: {src_path}")

        # Tier 1 duplicate check: source_url and (source_name, post_id)
        existing, reason = self.find_duplicate(
            session,
            source_name=downloaded.source_name,
            source_url=downloaded.source_url,
            post_id=downloaded.post_id,
        )
        if existing is not None:
            self._safe_unlink(src_path)
            return IngestResult(
                created=False,
                duplicate=True,
                item=existing,
                duplicate_reason=reason,
            )

        # Tier 2 duplicate check: SHA-256 content hash
        sha256_hash = compute_sha256(src_path)
        existing, reason = self.find_duplicate(
            session,
            source_name=downloaded.source_name,
            sha256_hash=sha256_hash,
        )
        if existing is not None:
            self._safe_unlink(src_path)
            return IngestResult(
                created=False,
                duplicate=True,
                item=existing,
                duplicate_reason=reason,
            )

        media_type = downloaded.media_type or detect_media_type_from_path(src_path) or "image"
        ext = src_path.suffix.lower() or (".mp4" if media_type == "video" else ".jpg")
        now = utcnow()
        bucket_dt = ensure_utc_naive(downloaded.posted_at) or now
        rel_original = Path("originals") / f"{bucket_dt:%Y}" / f"{bucket_dt:%m}" / f"{sha256_hash}{ext}"
        abs_original = self.settings.media_dir / rel_original
        abs_original.parent.mkdir(parents=True, exist_ok=True)

        self._move_to_storage(src_path, abs_original)
        file_size = abs_original.stat().st_size

        width = downloaded.width
        height = downloaded.height
        duration = downloaded.duration
        rel_thumb: Optional[Path] = Path("thumbs") / f"{sha256_hash}.webp"
        abs_thumb = self.settings.media_dir / rel_thumb

        if media_type == "image":
            try:
                img_w, img_h = generate_image_thumbnail(abs_original, abs_thumb)
                width, height = img_w, img_h
            except Exception as exc:
                logger.warning("Image thumbnail generation failed for %s: %s", abs_original.name, exc)
                rel_thumb = None
        else:
            p_w, p_h, p_dur = probe_video_metadata(abs_original)
            if p_w is not None:
                width = p_w
            if p_h is not None:
                height = p_h
            if p_dur is not None:
                duration = p_dur
            if not generate_video_thumbnail(abs_original, abs_thumb, duration=duration):
                rel_thumb = None

        item = MediaItem(
            subject_id=subject_id,
            file_path=rel_original.as_posix(),
            thumb_path=rel_thumb.as_posix() if rel_thumb else None,
            media_type=media_type,
            sha256_hash=sha256_hash,
            file_size=file_size,
            width=width,
            height=height,
            duration=duration,
            title=downloaded.title,
            source_name=downloaded.source_name,
            source_url=downloaded.source_url,
            post_id=downloaded.post_id,
            posted_at=ensure_utc_naive(downloaded.posted_at),
            downloaded_at=now,
        )
        session.add(item)
        session.flush()

        all_tag_names = list(downloaded.tags)
        if extra_tags:
            all_tag_names.extend(extra_tags)
        tags = self.get_or_create_tags(session, all_tag_names)
        for tag in tags:
            if item.id is not None and tag.id is not None:
                session.add(MediaTag(media_item_id=item.id, tag_id=tag.id))

        session.commit()
        session.refresh(item)
        return IngestResult(created=True, duplicate=False, item=item)

    def delete_media_item(self, session: Session, item: MediaItem) -> None:
        """Delete a MediaItem record from SQLite and remove its files from disk safely."""
        media_root = self.settings.media_dir.resolve()
        for rel in (item.file_path, item.thumb_path):
            if not rel:
                continue
            target = (media_root / rel).resolve()
            if target.is_relative_to(media_root):
                self._safe_unlink(target)

        session.delete(item)
        session.commit()

    @staticmethod
    def _move_to_storage(src: Path, dest: Path) -> None:
        """Atomically move a downloaded file into main storage, safely handling cross-volume EXDEV."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dest)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            tmp_dest = dest.with_name(f".{dest.name}.part")
            try:
                shutil.copy2(src, tmp_dest)
                os.replace(tmp_dest, dest)
            except Exception:
                MediaProcessor._safe_unlink(tmp_dest)
                raise
            MediaProcessor._safe_unlink(src)

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            if path.exists() and path.is_file():
                path.unlink()
        except OSError as exc:
            logger.debug("Could not unlink %s: %s", path, exc)
