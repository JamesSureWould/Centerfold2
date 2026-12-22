"""Modular source adapters package."""

from app.adapters.base import (
    AdapterError,
    AdapterInfo,
    DownloadedMedia,
    SearchResult,
    SourceAdapter,
)
from app.adapters.registry import AdapterRegistry, get_registry, register_adapter

__all__ = [
    "AdapterError",
    "AdapterInfo",
    "AdapterRegistry",
    "DownloadedMedia",
    "SearchResult",
    "SourceAdapter",
    "get_registry",
    "register_adapter",
]
