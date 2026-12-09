"""Single-admission contract for release-trusted, account-scoped module adapters.

This is *not* the external plugin ABI. Paths and the narrowly scoped publishing
credential must never be serialized to a manifest, browser or inference service.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx


@dataclass(frozen=True, slots=True, repr=False)
class ModuleContext:
    subject: str
    root: Path
    storage_url: str
    storage_token: str = field(repr=False)
    transport: Callable[[], httpx.BaseTransport]
    options: dict
    global_settings: dict
    global_revision: int
    account_revision: int
    stopping: Callable[[], bool]
    admit: Callable[[], bool]
