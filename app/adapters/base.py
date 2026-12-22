"""Abstract base class and normalized DTOs for modular source adapters."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".tiff",
    ".avif",
}
VIDEO_EXTENSIONS = {
    ".mp4",
    ".webm",
    ".mkv",
    ".mov",
    ".m4v",
    ".avi",
    ".flv",
}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

RATE_LIMIT_PATTERNS = (
    "429",
    "too many requests",
    "rate limit",
    "rate-limit",
    "slow down",
    "retry-after",
)


class AdapterError(Exception):
    """Raised when a source adapter fails to search or download."""

    def __init__(
        self,
        message: str,
        *,
        adapter_name: str = "",
        timed_out: bool = False,
        rate_limited: bool = False,
        returncode: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.adapter_name = adapter_name
        self.timed_out = timed_out
        self.rate_limited = rate_limited
        self.returncode = returncode


class SearchResult(BaseModel):
    """Normalized preview item returned by adapter.search()."""

    post_id: str
    source_name: str
    source_url: str
    download_url: str
    title: Optional[str] = None
    media_type: str = "image"  # "image", "video", or "unknown"
    preview_url: Optional[str] = None
    author: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    posted_at: Optional[datetime] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    extra: dict[str, Any] = Field(default_factory=dict)


class DownloadedMedia(BaseModel):
    """Normalized local downloaded media artifact ready for ingestion."""

    local_path: Path
    source_name: str
    source_url: str
    post_id: Optional[str] = None
    title: Optional[str] = None
    media_type: Optional[str] = None
    author: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    posted_at: Optional[datetime] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[float] = None
    extra: dict[str, Any] = Field(default_factory=dict)


class AdapterInfo(BaseModel):
    """Public metadata describing a registered adapter."""

    name: str
    display_name: str
    description: str
    supports_search: bool = True
    supports_url: bool = True
    available: bool = True


def detect_media_type_from_path(path: Path) -> Optional[str]:
    """Infer 'image' or 'video' from a file extension."""
    ext = path.suffix.lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    return None


class SourceAdapter(ABC):
    """Abstract base class for all external or local media source adapters."""

    name: str = "base"
    display_name: str = "Base Adapter"
    description: str = ""
    supports_search: bool = True
    supports_url: bool = True

    def __init__(
        self,
        timeout_seconds: int = 180,
        rate_limit_seconds: float = 1.5,
        config_dir: Optional[Path] = None,
    ) -> None:
        self.timeout_seconds = max(5, int(timeout_seconds))
        self.rate_limit_seconds = max(0.0, float(rate_limit_seconds))
        self.config_dir = config_dir
        self._rate_lock = threading.Lock()
        self._last_request_ts: float = 0.0

    def is_available(self) -> bool:
        """Return True if the adapter's runtime dependencies are installed."""
        return True

    def info(self) -> AdapterInfo:
        """Return public metadata for UI and API discovery."""
        return AdapterInfo(
            name=self.name,
            display_name=self.display_name,
            description=self.description,
            supports_search=self.supports_search,
            supports_url=self.supports_url,
            available=self.is_available(),
        )

    def _enforce_rate_limit(self) -> None:
        """Space out consecutive invocations to avoid triggering upstream rate limits."""
        if self.rate_limit_seconds <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            elapsed = now - self._last_request_ts
            if self._last_request_ts > 0 and elapsed < self.rate_limit_seconds:
                sleep_for = self.rate_limit_seconds - elapsed
                time.sleep(sleep_for)
            self._last_request_ts = time.monotonic()

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Optional[Path] = None,
        timeout: Optional[int] = None,
        allowed_returncodes: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[str]:
        """Run an external CLI safely with rate limiting, timeouts, and error classification."""
        self._enforce_rate_limit()
        effective_timeout = timeout or self.timeout_seconds
        logger.debug("[%s] Running command: %s", self.name, " ".join(cmd))

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AdapterError(
                f"Required binary '{cmd[0]}' is not installed on PATH.",
                adapter_name=self.name,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise AdapterError(
                f"Command timed out after {effective_timeout}s.",
                adapter_name=self.name,
                timed_out=True,
            ) from exc

        if proc.returncode not in allowed_returncodes:
            stderr = (proc.stderr or "").strip()
            stdout = (proc.stdout or "").strip()
            combined = f"{stderr}\n{stdout}".lower()
            is_rate_limited = any(pat in combined for pat in RATE_LIMIT_PATTERNS)
            detail = stderr or stdout or f"Exited with status {proc.returncode}"
            if len(detail) > 600:
                detail = detail[:600] + "..."
            raise AdapterError(
                detail,
                adapter_name=self.name,
                rate_limited=is_rate_limited,
                returncode=proc.returncode,
            )

        return proc

    @abstractmethod
    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        """Search or inspect a target query/URL and return preview metadata without ingesting."""

    @abstractmethod
    def fetch_updates(
        self,
        target_url_or_query: str,
        dest_dir: Path,
        since: Optional[datetime] = None,
        limit: int = 20,
    ) -> list[DownloadedMedia]:
        """Download new items for a profile, URL, or query into dest_dir."""

    def download_item(
        self,
        url_or_id: str,
        dest_dir: Path,
        metadata_hint: Optional[dict[str, Any]] = None,
    ) -> list[DownloadedMedia]:
        """Download a single selected item into dest_dir."""
        return self.fetch_updates(url_or_id, dest_dir=dest_dir, since=None, limit=5)
