"""Fixed local layouts shared by Web discovery and the API wheel build."""

from __future__ import annotations

import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

MODULE_ID = r"[a-z][a-z0-9_]{0,54}"
ASSET_BASENAME = r"[a-z][a-z0-9_-]{0,54}\.(js|css)"
PACKAGED_WEB = "web_modules"
WebCategory = Literal["application", "collection", "preprocessing"]
_WEB_CATEGORIES: tuple[tuple[str, WebCategory], ...] = (
    ("applications", "application"),
    ("collection", "collection"),
    ("preprocessing", "preprocessing"),
)
# Layout names are not public IDs. Upload routes and policy wiring use the original IDs.
_FIXED_IDS = {
    ("collection", "legacy_ear"): "collect_legacy_ear",
    ("collection", "librechat"): "collect_librechat",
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


def web_directories(root: Path) -> Iterator[tuple[Path, str, WebCategory]]:
    """Enumerate only direct category/module/web directories with local manifests."""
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
            web = module / "web"
            if web.is_symlink():
                raise ValueError(f"unsafe Web module directory: {module.name}/web")
            if web.is_dir():
                manifest = web / "manifest.json"
                if manifest.exists() or manifest.is_symlink():
                    module_id = _FIXED_IDS.get((category_dir, module.name), module.name)
                    yield web, module_id, category
