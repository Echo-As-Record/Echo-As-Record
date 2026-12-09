"""Stage selected official resources from a reviewed source tree at build time only."""

import json
import shutil
import sys
from pathlib import Path

import ear_api
from ear_api.module_manifests import discover_installed_modules
from ear_api.module_web_paths import regular_file


def install(names: list[str]) -> None:
    source = Path(__file__).resolve().parents[1] / "api/src/ear_api"
    target = Path(ear_api.__file__).resolve().parent
    if source == target or not names or discover_installed_modules(target):
        raise ValueError("requires an empty non-editable API distribution")
    catalog = discover_installed_modules(source)
    for name in names:
        item = catalog[name]
        directory = target / "installed_modules" / item.manifest.metadata.id
        directory.mkdir(parents=True)
        settings = json.loads((item.directory / "manifest.json").read_bytes()).get("settings_file")
        for leaf in ("manifest.json", *item.declared_assets, *((settings,) if settings else ())):
            path = item.directory / leaf
            if path.parent != item.directory or not regular_file(path):
                raise ValueError("unsafe module resource")
            shutil.copyfile(path, directory / leaf)
    if set(discover_installed_modules(target)) != set(names):
        raise ValueError("module selection did not survive installation")


if __name__ == "__main__":
    install(sys.argv[1:])
