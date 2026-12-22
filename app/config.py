"""Application settings loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the media cataloger."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    config_dir: Path = Path("data/config")
    media_dir: Path = Path("data/media")
    downloads_dir: Path = Path("data/downloads")
    db_path: Optional[Path] = None

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    scheduler_enabled: bool = True
    poll_tick_seconds: int = 30

    adapter_timeout_seconds: int = 180
    rate_limit_seconds: float = 1.5
    max_downloads_per_sync: int = 25

    enable_mock_adapter: bool = False

    @model_validator(mode="after")
    def _default_db_path_inside_config(self) -> "Settings":
        """Place the SQLite database inside `<config_dir>/db/catalog.db` unless overridden."""
        if self.db_path is None:
            self.db_path = self.config_dir / "db" / "catalog.db"
        return self

    @property
    def originals_dir(self) -> Path:
        return self.media_dir / "originals"

    @property
    def thumbs_dir(self) -> Path:
        return self.media_dir / "thumbs"

    @property
    def staging_dir(self) -> Path:
        """Temporary download staging directory prior to moving media into main storage."""
        return self.downloads_dir

    @property
    def gallery_dl_config_path(self) -> Path:
        return self.config_dir / "gallery-dl.conf"

    @property
    def yt_dlp_config_path(self) -> Path:
        return self.config_dir / "yt-dlp.conf"

    @property
    def cookies_path(self) -> Path:
        return self.config_dir / "cookies.txt"

    @property
    def database_url(self) -> str:
        assert self.db_path is not None
        return f"sqlite:///{self.db_path}"

    def ensure_directories(self) -> None:
        """Create required persistent storage, config, and temporary download directories."""
        assert self.db_path is not None
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
