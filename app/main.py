"""FastAPI application entrypoint, static mounts, and Jinja2 web UI routes."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.adapters.registry import AdapterRegistry, set_registry
from app.config import Settings, get_settings
from app.database import init_db, set_engine
from app.routers.api import router as api_router
from app.services.media_processor import MediaProcessor
from app.services.scheduler import AutoWatcherScheduler, SyncService

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


def create_app(
    settings: Optional[Settings] = None,
    *,
    registry: Optional[AdapterRegistry] = None,
) -> FastAPI:
    """Create and configure a FastAPI instance (supports isolated test configurations)."""
    cfg = settings or get_settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg.ensure_directories()
    engine = init_db(settings=cfg)
    set_engine(engine)

    active_registry = registry or AdapterRegistry.from_settings(cfg)
    set_registry(active_registry)

    processor = MediaProcessor(cfg)
    sync_service = SyncService(
        engine=engine,
        settings=cfg,
        registry=active_registry,
        processor=processor,
    )
    scheduler = AutoWatcherScheduler(sync_service=sync_service, settings=cfg)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        cfg.ensure_directories()
        scheduler.start()
        try:
            yield
        finally:
            scheduler.shutdown()

    application = FastAPI(
        title="ArchiveVault — Self-Hosted Media Catalog",
        description="Self-hosted media aggregation, auto-downloading, and booru-style gallery.",
        version="1.0.0",
        lifespan=lifespan,
    )

    application.state.settings = cfg
    application.state.engine = engine
    application.state.registry = active_registry
    application.state.processor = processor
    application.state.sync_service = sync_service
    application.state.scheduler = scheduler

    application.include_router(api_router)

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    application.mount(
        "/media",
        StaticFiles(directory=str(cfg.media_dir), check_dir=False),
        name="media",
    )

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    @application.get("/health")
    def health_check() -> dict[str, object]:
        return {
            "status": "ok",
            "scheduler_enabled": cfg.scheduler_enabled,
            "adapters": active_registry.names(),
        }

    @application.get("/", response_class=HTMLResponse)
    def gallery_page(request: Request, q: str = "") -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="gallery.html",
            context={"active_nav": "gallery", "initial_query": q},
        )

    @application.get("/discover", response_class=HTMLResponse)
    def discover_page(request: Request, q: str = "") -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="discover.html",
            context={"active_nav": "discover", "initial_query": q},
        )

    @application.get("/subscriptions", response_class=HTMLResponse)
    def subscriptions_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="subscriptions.html",
            context={"active_nav": "subscriptions"},
        )

    return application


_default_app: Optional[FastAPI] = None


def __getattr__(name: str):
    """Lazily construct the default FastAPI app when accessed as `app.main:app`."""
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
