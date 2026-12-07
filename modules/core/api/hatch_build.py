"""Bundle module-owned Web sources into non-editable API distributions."""

from __future__ import annotations

import json
import re
from pathlib import Path
from runpy import run_path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface  # pyright: ignore[reportMissingImports]


class WebAssetsBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        if version == "editable":
            # The editable API reads directly from the checkout at runtime.
            return
        package = Path(self.root).resolve() / "src/ear_api"
        # Reuse the stdlib-only layout checks without importing API runtime dependencies.
        layout = run_path(str(package / "module_web_paths.py"))
        source = layout["source_modules_root"](package)
        bundled = package / layout["PACKAGED_WEB"]
        internal = package / layout["PACKAGED_INTERNAL"]
        if source is None:
            # Building a wheel from the sdist: the files are already in the package.
            if not bundled.is_dir() or not internal.is_dir():
                raise ValueError("API module resources are missing")
            return
        if any(path.exists() or path.is_symlink() for path in (bundled, internal)):
            raise ValueError("API checkout must not contain staged module resources")

        prefix = bundled.relative_to(package.parent.parent)
        if self.target_name == "wheel":
            prefix = prefix.relative_to("src")
        # No static module IDs here: internal modules carry their own manifests.
        internal_prefix = prefix.parent / internal.name
        for directory, _, _ in layout["internal_directories"](source):
            manifest = directory / "manifest.json"
            if not layout["regular_file"](manifest) or manifest.stat().st_size > 16 * 1024:
                raise ValueError("unsafe internal module manifest")
            build_data["force_include"][str(manifest)] = (
                internal_prefix / manifest.relative_to(source)
            ).as_posix()
        for web, _, _ in layout["web_directories"](source):
            manifest = web / "manifest.json"
            if not layout["regular_file"](manifest) or manifest.stat().st_size > 16 * 1024:
                raise ValueError("unsafe module manifest")
            definition = json.loads(manifest.read_bytes()).get("settings_file")
            if definition is not None and (
                not isinstance(definition, str)
                or not re.fullmatch(layout["SETTINGS_BASENAME"], definition)
                or definition == manifest.name
                or not layout["regular_file"](web / definition)
                or (web / definition).stat().st_size > 16 * 1024
            ):
                raise ValueError("unsafe module settings definition")
            for asset in web.iterdir():
                if asset.name not in ("manifest.json", definition) and not re.fullmatch(
                    layout["ASSET_BASENAME"], asset.name
                ):
                    continue
                if not layout["regular_file"](asset):
                    raise ValueError(f"unsafe Web source file: {asset.relative_to(source)}")
                build_data["force_include"][str(asset)] = (
                    prefix / asset.relative_to(source)
                ).as_posix()
