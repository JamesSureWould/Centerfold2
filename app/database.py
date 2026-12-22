"""SQLite engine management, WAL setup, and FastAPI session dependency."""

from __future__ import annotations

from collections.abc import Generator
from typing import Optional

from sqlalchemy import Engine, event
from sqlmodel import Session, SQLModel, create_engine

from app.config import Settings, get_settings

# Ensure all SQLModel table definitions are registered before create_all().
import app.models  # noqa: F401

_engine: Optional[Engine] = None


def create_db_engine(settings: Optional[Settings] = None) -> Engine:
    """Create a configured SQLite engine with foreign keys and WAL mode enabled."""
    cfg = settings or get_settings()
    cfg.ensure_directories()

    engine = create_engine(
        cfg.database_url,
        echo=False,
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    return engine


def init_db(engine: Optional[Engine] = None, settings: Optional[Settings] = None) -> Engine:
    """Initialize global or provided database engine and create all tables."""
    global _engine
    target_engine = engine or create_db_engine(settings)
    SQLModel.metadata.create_all(target_engine)
    if engine is None:
        _engine = target_engine
    return target_engine


def get_engine() -> Engine:
    """Return the active engine, initializing it lazily if needed."""
    global _engine
    if _engine is None:
        _engine = init_db()
    return _engine


def set_engine(engine: Optional[Engine]) -> None:
    """Override the global engine (used in tests and custom app instances)."""
    global _engine
    _engine = engine


def get_session() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a scoped SQLModel session."""
    with Session(get_engine()) as session:
        yield session
