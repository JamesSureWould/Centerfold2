"""gallery-dl subprocess adapter for image galleries, boorus, and social profiles."""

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


def _parse_datetime(raw: Any) -> Optional[datetime]:
    """Best-effort parser for timestamps returned by gallery-dl extractors."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return ensure_utc_naive(raw)
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc).replace(tzinfo=None)
        except (ValueError, OSError, OverflowError):
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        for fmt in (
            None,
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
            "%Y%m%d",
            "%a %b %d %H:%M:%S %z %Y",
        ):
            try:
                if fmt is None:
                    dt = datetime.fromisoformat(text)
                else:
                    dt = datetime.strptime(text, fmt)
                return ensure_utc_naive(dt)
            except ValueError:
                continue
    return None


def _extract_tags(meta: dict[str, Any]) -> list[str]:
    """Extract and normalize tags from diverse gallery-dl extractor metadata structures."""
    raw_tags: list[str] = []

    for key in ("tags", "hashtags", "categories", "tag_list"):
        val = meta.get(key)
        if isinstance(val, list):
            for item in val:
                if isinstance(item, str):
                    raw_tags.append(item)
                elif isinstance(item, dict):
                    name = item.get("name") or item.get("tag")
                    if name:
                        raw_tags.append(str(name))
        elif isinstance(val, dict):
            for group_vals in val.values():
                if isinstance(group_vals, list):
                    raw_tags.extend(str(v) for v in group_vals)
        elif isinstance(val, str):
            sep = "," if "," in val else " "
            raw_tags.extend(val.split(sep))

    for key in ("tag_string", "tag_string_general", "tag_string_character", "tag_string_artist"):
        val = meta.get(key)
        if isinstance(val, str):
            raw_tags.extend(val.split())

    for key in ("category", "subcategory"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            raw_tags.append(val)

    normalized: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        clean = normalize_tag(tag)
        if clean and clean not in seen:
            seen.add(clean)
            normalized.append(clean)
    return normalized


def _extract_author(meta: dict[str, Any]) -> Optional[str]:
    for key in ("artist", "author", "username", "user", "uploader", "account"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            nested = val.get("name") or val.get("username") or val.get("nick")
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _extract_post_id(meta: dict[str, Any], fallback: str = "") -> Optional[str]:
    for key in (
        "post_id",
        "tweet_id",
        "illust_id",
        "submission_id",
        "id",
        "md5",
        "filename",
    ):
        val = meta.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return fallback or None


def _extract_source_url(meta: dict[str, Any], fallback: str) -> str:
    for key in ("post_url", "webpage_url", "source", "tweet_url", "url", "file_url"):
        val = meta.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val
    return fallback


def _extract_title(meta: dict[str, Any]) -> Optional[str]:
    for key in ("title", "caption", "description", "content", "filename"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            text = val.strip().splitlines()[0]
            return text[:240]
    return None


@register_adapter
class GalleryDlAdapter(SourceAdapter):
    """Subprocess wrapper around gallery-dl for images and short clips."""

    name = "gallery_dl"
    display_name = "gallery-dl"
    description = "Download galleries, artist profiles, and image boards via gallery-dl."
    supports_search = True
    supports_url = True

    def is_available(self) -> bool:
        return shutil.which("gallery-dl") is not None

    def _config_args(self) -> list[str]:
        """Include optional gallery-dl.conf and cookies.txt from the /config volume."""
        args: list[str] = []
        if self.config_dir is None:
            return args
        conf_file = self.config_dir / "gallery-dl.conf"
        if conf_file.is_file():
            args.extend(["--config", str(conf_file)])
        cookies_file = self.config_dir / "cookies.txt"
        if cookies_file.is_file():
            args.extend(["--cookies", str(cookies_file)])
        return args

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        """Inspect a gallery-dl compatible URL or extractor query without saving files."""
        target = query.strip()
        if not target:
            return []

        capped_limit = max(1, min(limit, 100))
        cmd = [
            "gallery-dl",
            *self._config_args(),
            "--dump-json",
            "--no-colors",
            "--range",
            f"1-{capped_limit}",
            "--sleep-request",
            str(self.rate_limit_seconds),
            target,
        ]
        proc = self._run_subprocess(cmd)

        try:
            payload = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise AdapterError(
                f"Failed to parse gallery-dl JSON output: {exc}",
                adapter_name=self.name,
            ) from exc

        results: list[SearchResult] = []
        directory_meta: dict[str, Any] = {}

        if not isinstance(payload, list):
            return results

        for idx, entry in enumerate(payload):
            if not isinstance(entry, list) or len(entry) < 2:
                continue
            code = entry[0]
            if code == 2 and isinstance(entry[1], dict):
                directory_meta = entry[1]
            elif code == 3 and len(entry) >= 3:
                media_url = str(entry[1])
                item_meta = entry[2] if isinstance(entry[2], dict) else {}
                merged = {**directory_meta, **item_meta}
                ext = Path(media_url.split("?", 1)[0]).suffix.lower()
                media_type = detect_media_type_from_path(Path(f"item{ext}")) or "image"
                post_id = _extract_post_id(merged, fallback=f"gdl_{idx + 1}") or f"gdl_{idx + 1}"
                source_url = _extract_source_url(merged, fallback=media_url)

                results.append(
                    SearchResult(
                        post_id=post_id,
                        source_name=self.name,
                        source_url=source_url,
                        download_url=source_url,
                        title=_extract_title(merged),
                        media_type=media_type,
                        preview_url=media_url if media_type == "image" else None,
                        author=_extract_author(merged),
                        tags=_extract_tags(merged),
                        posted_at=_parse_datetime(
                            merged.get("date") or merged.get("created_at") or merged.get("timestamp")
                        ),
                        width=merged.get("width") if isinstance(merged.get("width"), int) else None,
                        height=merged.get("height") if isinstance(merged.get("height"), int) else None,
                        extra={"media_url": media_url},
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
        """Download up to `limit` items via gallery-dl with JSON metadata sidecars."""
        target = target_url_or_query.strip()
        if not target:
            return []

        dest_dir.mkdir(parents=True, exist_ok=True)
        capped_limit = max(1, min(limit, 200))
        since_naive = ensure_utc_naive(since)

        cmd = [
            "gallery-dl",
            *self._config_args(),
            "--no-colors",
            "--no-part",
            "--write-metadata",
            "--range",
            f"1-{capped_limit}",
            "--sleep-request",
            str(self.rate_limit_seconds),
            "--sleep",
            str(min(self.rate_limit_seconds, 2.0)),
            "-D",
            str(dest_dir),
            target,
        ]
        self._run_subprocess(cmd, cwd=dest_dir)

        downloaded: list[DownloadedMedia] = []
        for file_path in sorted(dest_dir.rglob("*")):
            if not file_path.is_file() or file_path.suffix.lower() == ".json":
                continue
            media_type = detect_media_type_from_path(file_path)
            if media_type is None:
                continue

            meta = self._load_sidecar_metadata(file_path)
            posted_at = _parse_datetime(
                meta.get("date") or meta.get("created_at") or meta.get("timestamp")
            )
            if since_naive and posted_at and posted_at < since_naive:
                logger.debug("Skipping %s older than %s", file_path.name, since_naive)
                continue

            source_url = _extract_source_url(meta, fallback=target)
            post_id = _extract_post_id(meta, fallback=file_path.stem)

            downloaded.append(
                DownloadedMedia(
                    local_path=file_path,
                    source_name=self.name,
                    source_url=source_url,
                    post_id=post_id,
                    title=_extract_title(meta) or file_path.stem,
                    media_type=media_type,
                    author=_extract_author(meta),
                    tags=_extract_tags(meta),
                    posted_at=posted_at,
                    width=meta.get("width") if isinstance(meta.get("width"), int) else None,
                    height=meta.get("height") if isinstance(meta.get("height"), int) else None,
                    extra={"extractor": meta.get("category")},
                )
            )

        return downloaded

    @staticmethod
    def _load_sidecar_metadata(media_file: Path) -> dict[str, Any]:
        """Locate and load the gallery-dl JSON sidecar for a downloaded media file."""
        candidates = [
            Path(f"{media_file}.json"),
            media_file.with_suffix(".json"),
        ]
        for candidate in candidates:
            if candidate.exists():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
                except (OSError, json.JSONDecodeError):
                    return {}
        return {}
