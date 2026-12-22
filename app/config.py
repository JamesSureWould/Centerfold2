"""Application settings loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the media cataloger."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    media_dir: Path = Path("data/media")
    db_path: Path = Path("data/db/catalog.db")

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    scheduler_enabled: bool = True
    poll_tick_seconds: int = 30

    adapter_timeout_seconds: int = 180
    rate_limit_seconds: float = 1.5
    max_downloads_per_sync: int = 25

    enable_mock_adapter: bool = False

    @property
    def originals_dir(self) -> Path:
        return self.media_dir / "originals"

    @property
    def thumbs_dir(self) -> Path:
        return self.media_dir / "thumbs"

    @property
    def staging_dir(self) -> Path:
        return self.media_dir / "staging"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    def ensure_directories(self) -> None:
        """Create required persistent storage directories."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
