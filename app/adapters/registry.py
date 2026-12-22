"""Plug-and-play registry for discovering and managing source adapters."""

from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Optional, Type

from app.adapters.base import AdapterInfo, SourceAdapter
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_REGISTERED_CLASSES: dict[str, Type[SourceAdapter]] = {}


def register_adapter(cls: Type[SourceAdapter]) -> Type[SourceAdapter]:
    """Class decorator to register a SourceAdapter subclass automatically."""
    if not issubclass(cls, SourceAdapter):
        raise TypeError(f"{cls!r} must subclass SourceAdapter")
    if not cls.name or cls.name == "base":
        raise ValueError(f"Adapter {cls.__name__} must define a unique 'name'")
    _REGISTERED_CLASSES[cls.name] = cls
    return cls


class AdapterRegistry:
    """Holds instantiated adapters and resolves them by name."""

    def __init__(self) -> None:
        self._adapters: dict[str, SourceAdapter] = {}

    def register(self, adapter: SourceAdapter) -> None:
        """Register an instantiated adapter."""
        self._adapters[adapter.name] = adapter

    def unregister(self, name: str) -> None:
        """Remove an adapter by name if present."""
        self._adapters.pop(name, None)

    def get(self, name: str) -> SourceAdapter:
        """Fetch an adapter by name, raising KeyError if unknown."""
        if name not in self._adapters:
            available = ", ".join(sorted(self._adapters)) or "(none)"
            raise KeyError(f"Unknown adapter '{name}'. Available: {available}")
        return self._adapters[name]

    def has(self, name: str) -> bool:
        return name in self._adapters

    def names(self) -> list[str]:
        return sorted(self._adapters.keys())

    def all(self) -> list[SourceAdapter]:
        return [self._adapters[k] for k in self.names()]

    def list_info(self) -> list[AdapterInfo]:
        return [adapter.info() for adapter in self.all()]

    @classmethod
    def discover_adapter_modules(cls) -> None:
        """Import all sibling modules under app.adapters so @register_adapter decorators run."""
        import app.adapters as adapters_pkg

        for module_info in pkgutil.iter_modules(adapters_pkg.__path__):
            if module_info.name in {"base", "registry"} or module_info.name.startswith("_"):
                continue
            full_name = f"app.adapters.{module_info.name}"
            try:
                importlib.import_module(full_name)
            except Exception as exc:  # pragma: no cover - defensive logging
                logger.warning("Failed to import adapter module %s: %s", full_name, exc)

    @classmethod
    def from_settings(cls, settings: Optional[Settings] = None) -> "AdapterRegistry":
        """Build a registry with all discovered adapters configured from Settings."""
        cfg = settings or get_settings()
        cls.discover_adapter_modules()
        registry = cls()

        for adapter_name, adapter_cls in sorted(_REGISTERED_CLASSES.items()):
            if adapter_name == "mock" and not cfg.enable_mock_adapter:
                continue
            instance = adapter_cls(
                timeout_seconds=cfg.adapter_timeout_seconds,
                rate_limit_seconds=cfg.rate_limit_seconds,
                config_dir=cfg.config_dir,
            )
            registry.register(instance)

        return registry


_default_registry: Optional[AdapterRegistry] = None


def get_registry() -> AdapterRegistry:
    """Return the active default adapter registry."""
    global _default_registry
    if _default_registry is None:
        _default_registry = AdapterRegistry.from_settings()
    return _default_registry


def set_registry(registry: Optional[AdapterRegistry]) -> None:
    """Override the default adapter registry (used in tests and app factory)."""
    global _default_registry
    _default_registry = registry
