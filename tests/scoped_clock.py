from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any, Callable


class _ModuleClock:
    """Delegate unchanged clock functions without mutating the stdlib module."""

    def __init__(self, original: Any, overrides: dict[str, Callable[..., Any]]) -> None:
        self._original = original
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._original, name)


def patch_module_clock(
    monkeypatch: Any, module: ModuleType | str, **overrides: Callable[..., Any]
) -> None:
    """Replace one consumer's clock binding; pytest restores it after the test."""
    target = importlib.import_module(module) if isinstance(module, str) else module
    monkeypatch.setattr(target, "time", _ModuleClock(target.time, overrides))
