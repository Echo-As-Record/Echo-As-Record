"""Fixed local layouts shared by Web discovery and the API wheel build."""

from __future__ import annotations

import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

MODULE_ID = r"[a-z][a-z0-9_]{0,54}"
ASSET_BASENAME = r"[a-z][a-z0-9_-]{0,54}\.(js|css)"
SETTINGS_BASENAME = r"[a-z][a-z0-9_-]{0,63}\.json"
RETIRED_MODULES = frozenset({"legacy_ear", "librechat", "collect_librechat"})
PACKAGED_WEB = "web_modules"
PACKAGED_INTERNAL = "internal_modules"
InternalCategory = Literal["core", "extraction"]
WebCategory = Literal["application", "collection", "preprocessing", "client_support"]
_WEB_CATEGORIES: tuple[tuple[str, WebCategory], ...] = (
    ("applications", "application"),
    ("client_support", "client_support"),
    ("collection", "collection"),
    ("preprocessing", "preprocessing"),
)
# Layout names are not public IDs. Upload routes and policy wiring use the original IDs.
_FIXED_IDS = {
    ("preprocessing", "recording"): "recording_upload",
    ("preprocessing", "location"): "location_upload",
}


def regular_file(path: Path) -> bool:
    """Reject non-regular files and symlinks, including in parent directories."""
    try:
        return stat.S_ISREG(path.lstat().st_mode) and path.resolve(strict=True) == path
    except (OSError, RuntimeError):
        return False


def source_modules_root(package_dir: Path) -> Path | None:
    """Recognize only the checkout directly containing this API source package."""
    modules = package_dir.parent.parent.parent.parent
    if (
        modules.name == "modules"
        and package_dir == modules / "core/api/src/ear_api"
        and regular_file(modules.parent / "pyproject.toml")
    ):
        return modules
    return None


def internal_directories(root: Path) -> Iterator[tuple[Path, str, InternalCategory]]:
    """Internal registrations are inventory, never extension packages or account controls."""
    # The worker is an internal component of Activities & Notes. Its
    # registration ID and category remain stable for existing deployments.
    activity = root / "applications/activity_notes/activity"
    manifest = activity / "manifest.json"
    if manifest.is_symlink() or (manifest.exists() and not regular_file(manifest)):
        raise ValueError("unsafe activity worker manifest")
    if manifest.is_file():
        yield activity, "activity", "extraction"

    categories: tuple[InternalCategory, ...] = ("core", "extraction")
    for category in categories:
        base = root / category
        if root.is_symlink() or base.is_symlink() or (base.exists() and not base.is_dir()):
            raise ValueError("unsafe internal module directory")
        if not base.is_dir():
            continue
        for directory in sorted(base.iterdir()):
            if directory.is_symlink() or not re.fullmatch(MODULE_ID, directory.name):
                continue
            manifest = directory / "manifest.json"
            if manifest.is_symlink() or (manifest.exists() and not regular_file(manifest)):
                raise ValueError("unsafe internal module manifest")
            if manifest.is_file():
                yield directory, directory.name, category


def web_directories(root: Path) -> Iterator[tuple[Path, str, WebCategory]]:
    """Canonical packages use module/manifest.json; also load the legacy Web layout."""
    for category_dir, category in _WEB_CATEGORIES:
        base = root / category_dir
        for path in (root, base):
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                raise ValueError(f"unsafe Web module directory: {path.name}")
        if not base.is_dir():
            continue
        for module in base.iterdir():
            if not re.fullmatch(MODULE_ID, module.name) or module.is_symlink():
                continue
            if module.name in RETIRED_MODULES:
                continue
            web = module / "web"
            if web.is_symlink():
                raise ValueError(f"unsafe Web module directory: {module.name}/web")
            current = module / "manifest.json"
            legacy = web / "manifest.json"
            if current.exists() or current.is_symlink():
                if legacy.exists() or legacy.is_symlink():
                    raise ValueError(f"ambiguous module registration: {module.name}")
                yield module, module.name, category
            elif legacy.exists() or legacy.is_symlink():
                # Old published layouts use directory aliases for two public IDs.
                module_id = _FIXED_IDS.get((category_dir, module.name), module.name)
                yield web, module_id, category
