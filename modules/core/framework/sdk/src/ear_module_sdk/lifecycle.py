"""Single-admission ports for release-trusted account adapters (not the external ABI)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True, repr=False)
class ModuleContext:
    subject: str
    module_id: str
    root: Path  # Private account x module directory, not the account runtime root.
    capabilities: Mapping[str, object]
    options: dict
    global_settings: dict
    account_settings: dict
    global_revision: int
    account_revision: int
    stopping: Callable[[], bool]
    admit: Callable[[], bool]
    authorized: Callable[[], bool]
    request_id: str | None = None  # Current, explicitly confirmed durable request, if any.


@dataclass(frozen=True, slots=True, repr=False)
class ServiceContext:
    """Minimal scope for a synchronous module-owned service; no consumer credentials."""

    subject: str
    module_id: str
    root: Path
    global_settings: Mapping
    account_settings: Mapping
