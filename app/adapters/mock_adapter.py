"""Offline synthetic source adapter for deterministic tests and local demos."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw

from app.adapters.base import DownloadedMedia, SearchResult, SourceAdapter
from app.adapters.registry import register_adapter
from app.models import ensure_utc_naive, normalize_tag, utcnow


def _deterministic_palette(seed: str) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    bg = (20 + digest[0] % 60, 24 + digest[1] % 60, 32 + digest[2] % 70)
    fg = (120 + digest[3] % 120, 110 + digest[4] % 120, 100 + digest[5] % 120)
    accent = (160 + digest[6] % 90, 130 + digest[7] % 110, 90 + digest[8] % 120)
    return bg, fg, accent


def generate_sample_image(path: Path, seed: str, width: int = 640, height: int = 480) -> Path:
    """Create a deterministic, visually distinct PNG image on disk using Pillow."""
    bg, fg, accent = _deterministic_palette(seed)
    img = Image.new("RGB", (width, height), color=bg)
    draw = ImageDraw.Draw(img)

    # Diagonal bands and geometric shapes so thumbnails look crisp and unique per seed.
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    cx = int(width * (0.25 + (digest[9] / 255.0) * 0.5))
    cy = int(height * (0.25 + (digest[10] / 255.0) * 0.5))
    radius = int(min(width, height) * (0.18 + (digest[11] / 255.0) * 0.18))

    draw.rectangle([0, height - 90, width, height], fill=(bg[0] // 2, bg[1] // 2, bg[2] // 2))
    draw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=fg)
    draw.polygon(
        [
            (width * 0.1, height * 0.8),
            (cx, cy - radius // 2),
            (width * 0.9, height * 0.85),
        ],
        outline=accent,
        width=4,
    )
    draw.text((24, height - 62), f"MOCK ASSET // {seed[:48]}", fill=(235, 240, 245))
    draw.text((24, height - 38), f"{width}x{height} synthetic sample", fill=accent)

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return path


def generate_sample_video(
    path: Path,
    seed: str,
    width: int = 320,
    height: int = 240,
    duration_seconds: float = 1.5,
) -> Path:
    """Generate a tiny valid MP4 clip with ffmpeg (deterministic per seed)."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required to generate synthetic MP4 video samples")

    bg, _, _ = _deterministic_palette(seed)
    hex_color = f"0x{bg[0]:02x}{bg[1]:02x}{bg[2]:02x}"
    path.parent.mkdir(parents=True, exist_ok=True)

    # Deterministic color + animated box so different seeds produce distinct SHA-256 hashes.
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    x_offset = 10 + (digest[0] % 80)
    y_offset = 10 + (digest[1] % 60)
    vf = (
        f"drawbox=x={x_offset}+t*20:y={y_offset}:w=48:h=48:color=white@0.85:t=fill"
    )

    cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"color=c={hex_color}:s={width}x{height}:d={duration_seconds}:r=12",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    if proc.returncode != 0 or not path.exists():
        raise RuntimeError(f"ffmpeg failed generating sample video: {proc.stderr.strip()}")
    return path


@register_adapter
class MockSourceAdapter(SourceAdapter):
    """Offline adapter generating deterministic local images and short videos."""

    name = "mock"
    display_name = "Mock Local Source"
    description = "Offline deterministic generator for images and videos (no network calls)."
    supports_search = True
    supports_url = True

    def __init__(
        self,
        timeout_seconds: int = 60,
        rate_limit_seconds: float = 0.0,
        config_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(
            timeout_seconds=timeout_seconds,
            rate_limit_seconds=0.0,
            config_dir=config_dir,
        )

    def _build_catalog_specs(self, query: str, limit: int) -> list[dict[str, Any]]:
        """Generate deterministic synthetic entries for any query or URL."""
        cleaned = query.strip() or "sample"
        slug = normalize_tag(cleaned.replace("https://", "").replace("http://", "")) or "sample"
        base_time = utcnow().replace(microsecond=0)

        # If caller passes a direct mock:// or https://mock.local/post/<id> URL, emit single item.
        if cleaned.startswith(("mock://", "https://mock.local/post/")):
            post_id = cleaned.rstrip("/").split("/")[-1]
            is_video = "video" in cleaned.lower() or post_id.endswith("_vid")
            return [
                {
                    "post_id": post_id,
                    "source_url": f"https://mock.local/post/{post_id}",
                    "title": f"Mock Item {post_id}",
                    "media_type": "video" if is_video else "image",
                    "author": "mock_creator",
                    "tags": [t for t in [normalize_tag(post_id), "mock_source", "clip" if is_video else "artwork"] if t],
                    "posted_at": base_time - timedelta(minutes=5),
                    "width": 320 if is_video else 640,
                    "height": 240 if is_video else 480,
                    "duration": 1.5 if is_video else None,
                    "seed": f"single:{post_id}",
                }
            ]

        count = max(1, min(limit, 8))
        force_video = "video" in cleaned.lower() or "clip" in cleaned.lower()
        force_image = "image" in cleaned.lower() or "photo" in cleaned.lower()

        specs: list[dict[str, Any]] = []
        for idx in range(count):
            if force_video:
                media_type = "video"
            elif force_image:
                media_type = "image"
            else:
                # Include one video clip when ffmpeg is available so mixed galleries work out of the box.
                media_type = "video" if (idx == count - 1 and count >= 2 and shutil.which("ffmpeg")) else "image"

            post_id = f"{slug}_{idx + 1:03d}"
            extra_tag = "motion_clip" if media_type == "video" else ("portrait" if idx % 2 == 0 else "landscape")
            tags = list(
                dict.fromkeys(
                    t
                    for t in [slug, extra_tag, "mock_source", f"series_{idx % 2 + 1}"]
                    if t
                )
            )
            specs.append(
                {
                    "post_id": post_id,
                    "source_url": f"https://mock.local/{slug}/post/{post_id}",
                    "title": f"{cleaned} — Sample #{idx + 1}",
                    "media_type": media_type,
                    "author": f"{slug}_studio",
                    "tags": tags,
                    "posted_at": base_time - timedelta(hours=idx + 1),
                    "width": 320 if media_type == "video" else (640 if idx % 2 == 0 else 480),
                    "height": 240 if media_type == "video" else (480 if idx % 2 == 0 else 640),
                    "duration": 1.5 if media_type == "video" else None,
                    "seed": f"{slug}:{post_id}:{media_type}",
                }
            )
        return specs

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        specs = self._build_catalog_specs(query, limit=min(limit, 6))
        return [
            SearchResult(
                post_id=spec["post_id"],
                source_name=self.name,
                source_url=spec["source_url"],
                download_url=spec["source_url"],
                title=spec["title"],
                media_type=spec["media_type"],
                preview_url=None,
                author=spec["author"],
                tags=spec["tags"],
                posted_at=spec["posted_at"],
                width=spec["width"],
                height=spec["height"],
                duration=spec["duration"],
            )
            for spec in specs
        ]

    def fetch_updates(
        self,
        target_url_or_query: str,
        dest_dir: Path,
        since: Optional[datetime] = None,
        limit: int = 20,
    ) -> list[DownloadedMedia]:
        dest_dir.mkdir(parents=True, exist_ok=True)
        since_naive = ensure_utc_naive(since)
        specs = self._build_catalog_specs(target_url_or_query, limit=min(limit, 4))

        downloaded: list[DownloadedMedia] = []
        for spec in specs:
            if since_naive and spec["posted_at"] and spec["posted_at"] < since_naive:
                continue

            if spec["media_type"] == "video" and shutil.which("ffmpeg"):
                out_path = dest_dir / f"{spec['post_id']}.mp4"
                generate_sample_video(
                    out_path,
                    seed=spec["seed"],
                    width=spec["width"],
                    height=spec["height"],
                    duration_seconds=spec["duration"] or 1.5,
                )
                actual_type = "video"
            else:
                out_path = dest_dir / f"{spec['post_id']}.png"
                generate_sample_image(
                    out_path,
                    seed=spec["seed"],
                    width=spec["width"],
                    height=spec["height"],
                )
                actual_type = "image"

            downloaded.append(
                DownloadedMedia(
                    local_path=out_path,
                    source_name=self.name,
                    source_url=spec["source_url"],
                    post_id=spec["post_id"],
                    title=spec["title"],
                    media_type=actual_type,
                    author=spec["author"],
                    tags=spec["tags"],
                    posted_at=spec["posted_at"],
                    width=spec["width"],
                    height=spec["height"],
                    duration=spec["duration"] if actual_type == "video" else None,
                )
            )

        return downloaded
