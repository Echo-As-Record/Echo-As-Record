"""Build optional stock module assets separately from the host."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from runpy import run_path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface  # pyright: ignore[reportMissingImports]


class WebAssetsBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        if version == "editable":
            # The editable API reads directly from the checkout at runtime.
            return
        excluded = set()
        if os.environ.get("EAR_STOCK_WEB_SEPARATE_READER") == "1":
            excluded.add("sequential_records")
        if os.environ.get("EAR_STOCK_WEB_SEPARATE_ACTIVITY") == "1":
            excluded.update(("activity_notes", "activity"))
        if os.environ.get("EAR_STOCK_WEB_SEPARATE_RECORDING") == "1":
            excluded.add("recording_upload")
        root = Path(self.root).resolve()
        source = root.parent.parent
        layout_file = source / "core/api/src/ear_api/module_web_paths.py"
        if not layout_file.is_file():
            # Wheel from our sdist, where assets were already validated and staged.
            resources = root / "src/ear_api"
            if not (resources / "web_modules").is_dir():
                raise ValueError("missing stock module resources")
            for asset in resources.rglob("*"):
                relative = asset.relative_to(resources)
                if not excluded.isdisjoint(relative.parts) or (
                    "recording_upload" in excluded and "recording" in relative.parts
                ):
                    continue
                if asset.is_file():
                    build_data["force_include"][str(asset)] = (
                        Path("ear_api") / relative
                    ).as_posix()
            return
        layout = run_path(str(layout_file))
        prefix = Path("ear_api") / layout["PACKAGED_WEB"]
        if self.target_name != "wheel":
            prefix = Path("src") / prefix
        internal_prefix = prefix.parent / layout["PACKAGED_INTERNAL"]
        for directory, module_id, category in layout["internal_directories"](source):
            if category == "core" or module_id in excluded:
                continue
            manifest = directory / "manifest.json"
            if not layout["regular_file"](manifest) or manifest.stat().st_size > 16 * 1024:
                raise ValueError("unsafe internal module manifest")
            build_data["force_include"][str(manifest)] = (
                internal_prefix / manifest.relative_to(source)
            ).as_posix()
        for web, module_id, _ in layout["web_directories"](source):
            if module_id in excluded:
                continue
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
