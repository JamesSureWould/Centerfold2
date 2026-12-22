"""yt-dlp subprocess adapter for short videos, clips, and video channels."""

from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.adapters.base import (
    AdapterError,
    DownloadedMedia,
    SearchResult,
    SourceAdapter,
    detect_media_type_from_path,
)
from app.adapters.registry import register_adapter
from app.models import ensure_utc_naive, normalize_tag

logger = logging.getLogger(__name__)


def _parse_ytdlp_datetime(meta: dict[str, Any]) -> Optional[datetime]:
    """Extract upload timestamp from yt-dlp info JSON."""
    ts = meta.get("timestamp") or meta.get("release_timestamp")
    if isinstance(ts, (int, float)):
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc).replace(tzinfo=None)
        except (ValueError, OSError, OverflowError):
            pass

    upload_date = meta.get("upload_date")
    if isinstance(upload_date, str) and len(upload_date) == 8 and upload_date.isdigit():
        try:
            return datetime.strptime(upload_date, "%Y%m%d")
        except ValueError:
            pass
    return None


def _extract_ytdlp_tags(meta: dict[str, Any]) -> list[str]:
    """Normalize tags and categories from yt-dlp info JSON."""
    raw: list[str] = []
    for key in ("tags", "categories"):
        vals = meta.get(key)
        if isinstance(vals, list):
            raw.extend(str(v) for v in vals if v)
    extractor = meta.get("extractor_key") or meta.get("extractor")
    if isinstance(extractor, str) and extractor.strip():
        raw.append(extractor)

    result: list[str] = []
    seen: set[str] = set()
    for tag in raw:
        cleaned = normalize_tag(tag)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


@register_adapter
class YtDlpAdapter(SourceAdapter):
    """Subprocess wrapper around yt-dlp for short video clips and playlists."""

    name = "yt_dlp"
    display_name = "yt-dlp"
    description = "Download videos, short clips, and channel feeds via yt-dlp."
    supports_search = True
    supports_url = True

    def is_available(self) -> bool:
        return shutil.which("yt-dlp") is not None

    def _config_args(self) -> list[str]:
        """Include optional yt-dlp.conf and cookies.txt from the /config volume."""
        args: list[str] = []
        if self.config_dir is None:
            return args
        conf_file = self.config_dir / "yt-dlp.conf"
        if conf_file.is_file():
            args.extend(["--config-locations", str(conf_file)])
        cookies_file = self.config_dir / "cookies.txt"
        if cookies_file.is_file():
            args.extend(["--cookies", str(cookies_file)])
        return args

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        """Search via yt-dlp or inspect a video/playlist URL without downloading files."""
        cleaned = query.strip()
        if not cleaned:
            return []

        capped_limit = max(1, min(limit, 50))
        target = cleaned if _is_url(cleaned) else f"ytsearch{capped_limit}:{cleaned}"

        cmd = [
            "yt-dlp",
            *self._config_args(),
            "--dump-single-json",
            "--flat-playlist",
            "--no-warnings",
            "--playlist-end",
            str(capped_limit),
            "--sleep-requests",
            str(self.rate_limit_seconds),
            target,
        ]
        proc = self._run_subprocess(cmd)

        try:
            data = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise AdapterError(
                f"Failed to parse yt-dlp JSON output: {exc}",
                adapter_name=self.name,
            ) from exc

        entries = data.get("entries") if isinstance(data, dict) and "entries" in data else [data]
        results: list[SearchResult] = []
        for idx, entry in enumerate(entries or []):
            if not isinstance(entry, dict):
                continue
            post_id = str(entry.get("id") or f"yt_{idx + 1}")
            url = (
                entry.get("webpage_url")
                or entry.get("original_url")
                or entry.get("url")
                or cleaned
            )
            if isinstance(url, str) and not _is_url(url) and entry.get("ie_key") == "Youtube":
                url = f"https://www.youtube.com/watch?v={url}"

            thumb = entry.get("thumbnail")
            if not thumb and isinstance(entry.get("thumbnails"), list) and entry["thumbnails"]:
                last_thumb = entry["thumbnails"][-1]
                if isinstance(last_thumb, dict):
                    thumb = last_thumb.get("url")

            results.append(
                SearchResult(
                    post_id=post_id,
                    source_name=self.name,
                    source_url=str(url),
                    download_url=str(url),
                    title=entry.get("title"),
                    media_type="video",
                    preview_url=thumb,
                    author=entry.get("uploader") or entry.get("channel"),
                    tags=_extract_ytdlp_tags(entry),
                    posted_at=_parse_ytdlp_datetime(entry),
                    width=entry.get("width") if isinstance(entry.get("width"), int) else None,
                    height=entry.get("height") if isinstance(entry.get("height"), int) else None,
                    duration=(
                        float(entry["duration"])
                        if isinstance(entry.get("duration"), (int, float))
                        else None
                    ),
                    extra={"extractor": entry.get("extractor_key") or entry.get("ie_key")},
                )
            )
            if len(results) >= capped_limit:
                break

        return results

    def fetch_updates(
        self,
        target_url_or_query: str,
        dest_dir: Path,
        since: Optional[datetime] = None,
        limit: int = 20,
    ) -> list[DownloadedMedia]:
        """Download up to `limit` video clips via yt-dlp with `.info.json` metadata."""
        cleaned = target_url_or_query.strip()
        if not cleaned:
            return []

        dest_dir.mkdir(parents=True, exist_ok=True)
        capped_limit = max(1, min(limit, 100))
        target = cleaned if _is_url(cleaned) else f"ytsearch{capped_limit}:{cleaned}"
        since_naive = ensure_utc_naive(since)

        cmd = [
            "yt-dlp",
            *self._config_args(),
            "--no-warnings",
            "--no-overwrites",
            "--restrict-filenames",
            "--write-info-json",
            "--playlist-end",
            str(capped_limit),
            "--max-downloads",
            str(capped_limit),
            "--sleep-requests",
            str(self.rate_limit_seconds),
            "--sleep-interval",
            str(max(1, int(self.rate_limit_seconds))),
            "--merge-output-format",
            "mp4",
            "-f",
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "-o",
            str(dest_dir / "%(id)s.%(ext)s"),
        ]
        if since_naive is not None:
            cmd.extend(["--dateafter", since_naive.strftime("%Y%m%d")])
        cmd.append(target)

        # yt-dlp returns exit code 101 when --max-downloads stops a playlist download cleanly.
        self._run_subprocess(cmd, cwd=dest_dir, allowed_returncodes=(0, 101))

        downloaded: list[DownloadedMedia] = []
        for file_path in sorted(dest_dir.iterdir()):
            if not file_path.is_file() or file_path.name.endswith(".info.json"):
                continue
            media_type = detect_media_type_from_path(file_path)
            if media_type is None:
                continue

            meta = self._load_info_json(file_path)
            posted_at = _parse_ytdlp_datetime(meta)
            if since_naive and posted_at and posted_at < since_naive:
                continue

            source_url = str(
                meta.get("webpage_url")
                or meta.get("original_url")
                or (cleaned if _is_url(cleaned) else f"yt-dlp://{file_path.stem}")
            )
            post_id = str(meta.get("id") or file_path.stem)

            downloaded.append(
                DownloadedMedia(
                    local_path=file_path,
                    source_name=self.name,
                    source_url=source_url,
                    post_id=post_id,
                    title=meta.get("title") or file_path.stem,
                    media_type=media_type,
                    author=meta.get("uploader") or meta.get("channel"),
                    tags=_extract_ytdlp_tags(meta),
                    posted_at=posted_at,
                    width=meta.get("width") if isinstance(meta.get("width"), int) else None,
                    height=meta.get("height") if isinstance(meta.get("height"), int) else None,
                    duration=(
                        float(meta["duration"])
                        if isinstance(meta.get("duration"), (int, float))
                        else None
                    ),
                    extra={"extractor": meta.get("extractor_key")},
                )
            )

        return downloaded

    @staticmethod
    def _load_info_json(media_file: Path) -> dict[str, Any]:
        candidate = media_file.with_suffix(".info.json")
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                return {}
        return {}
