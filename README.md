# ArchiveVault — Self-Hosted Media Aggregator & Catalog

A self-hosted, Dockerized web application that searches multiple external media sources, downloads images and short video clips on demand, automatically polls followed profiles/queries for new posts, and catalogs everything into a fast dark-mode gallery with booru-style search, tags, and original source links.

## Features

- **Modular Source Adapters (`app/adapters/`):** Plug-and-play `SourceAdapter` registry with built-in wrappers for `gallery-dl` and `yt-dlp` (with timeouts, metadata extraction, and rate-limit safety), plus an offline `mock` adapter for local testing.
- **Two-Tier Deduplication & Processing (`app/services/media_processor.py`):** Prevents duplicates using both `source_url`/`post_id` checks and SHA-256 content hashes. Generates WebP thumbnails via Pillow (images) and `ffmpeg`/`ffprobe` (videos).
- **Background Auto-Watcher (`app/services/scheduler.py`):** APScheduler worker polling active subscriptions on configurable intervals, importing tags from source metadata, and logging every sync in `job_logs`.
- **Booru-Style Search (`app/services/search_parser.py`):** Filter by subject names, `+tag`, `-tag`, `type:image`, `type:video`, and `source:<adapter>`.
- **Zero-Build Dark-Mode UI (`templates/`):** Served directly by FastAPI using Jinja2, Tailwind CSS (CDN), and Alpine.js — featuring a responsive masonry/grid gallery, lazy loading, hover-to-preview video clips, bulk tag editing, lightbox inspection modal, Discover page, and Subscriptions/Logs manager.

## Quick Start (Docker Compose)

1. Copy the example environment file (optional):
   ```bash
   cp .env.example .env
   ```
2. Build and start the container:
   ```bash
   docker compose up -d --build
   ```
3. Open [http://localhost:8000](http://localhost:8000) in your browser.

Persistent media files and the SQLite catalog are stored in `./data/media` (mounted to `/data/media`) and `./data/db` (mounted to `/data/db`).

## Booru Search Syntax

| Token | Meaning |
| --- | --- |
| `alice` or `"Studio Name"` | Matches subject name/slug, tag, or title |
| `subject:alice` | Strictly matches items assigned to subject `alice` |
| `+portrait` | Requires tag `portrait` |
| `-sketch` | Excludes items with tag `sketch` |
| `type:image` / `type:video` | Filters by media type |
| `source:gallery_dl` / `source:yt_dlp` | Filters by source adapter |

Example: `alice +portrait -blurry type:image source:gallery_dl`

## Adding a Custom Source Adapter

Drop a new Python module in `app/adapters/` (e.g., `app/adapters/my_site_adapter.py`), subclass `SourceAdapter`, and decorate it with `@register_adapter`:

```python
from app.adapters.base import DownloadedMedia, SearchResult, SourceAdapter
from app.adapters.registry import register_adapter

@register_adapter
class MySiteAdapter(SourceAdapter):
    name = "my_site"
    display_name = "My Site"
    description = "Custom extractor"

    def search(self, query: str, limit: int = 20) -> list[SearchResult]:
        ...

    def fetch_updates(self, target_url_or_query, dest_dir, since=None, limit=20) -> list[DownloadedMedia]:
        ...
```

`AdapterRegistry.discover_adapter_modules()` automatically loads and exposes it in the API and UI without modifying core code.

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -v
```

All tests run completely offline using `app/adapters/mock_adapter.py` (no external network requests).

To try the UI locally with synthetic offline data enabled:

```bash
ENABLE_MOCK_ADAPTER=true MEDIA_DIR=./data/media DB_PATH=./data/db/catalog.db uvicorn app.main:app --reload
```
