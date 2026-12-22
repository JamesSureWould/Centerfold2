"""Shared pytest fixtures providing isolated SQLite DB, media dirs, and offline mock adapter."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.config import Settings
from app.main import create_app


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        media_dir=tmp_path / "media",
        db_path=tmp_path / "db" / "test_catalog.db",
        scheduler_enabled=False,
        enable_mock_adapter=True,
        adapter_timeout_seconds=30,
        rate_limit_seconds=0.0,
        max_downloads_per_sync=10,
        log_level="WARNING",
    )


@pytest.fixture()
def app_instance(test_settings: Settings):
    return create_app(test_settings)


@pytest.fixture()
def client(app_instance):
    with TestClient(app_instance) as test_client:
        yield test_client


@pytest.fixture()
def db_session(app_instance):
    with Session(app_instance.state.engine) as session:
        yield session
