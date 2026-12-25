"""在新的输出目录装配本地源码包；不读取实例配置，也不安装或启动服务。"""

import argparse
import importlib.metadata
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Core 只复制平台运行时，不交付任何功能模块的实现、清单或算法契约。
CORE_FILES = (
    "contracts/ui/call.schema.json",
    "contracts/ui/page.schema.json",
    "src/__init__.py",
    "src/ear_core/__init__.py",
    "src/ear_core/__main__.py",
    "src/ear_core/auth.py",
    "src/ear_core/common.py",
    "src/ear_core/config.py",
    "src/ear_core/database.py",
    "src/ear_core/event_query.py",
    "src/ear_core/gateway/__init__.py",
    "src/ear_core/gateway/calls.py",
    "src/ear_core/gateway/ui.py",
    "src/ear_core/http/__init__.py",
    "src/ear_core/http/errors.py",
    "src/ear_core/http/limits.py",
    "src/ear_core/modules/__init__.py",
    "src/ear_core/modules/access.py",
    "src/ear_core/modules/api.py",
    "src/ear_core/modules/catalog.py",
    "src/ear_core/modules/description.py",
    "src/ear_core/modules/models.py",
    "src/ear_core/modules/settings.py",
    "src/ear_core/processing/__init__.py",
    "src/ear_core/processing/capabilities.py",
    "src/ear_core/processing/consent_migration.py",
    "src/ear_core/processing/consents.py",
    "src/ear_core/processing/context.py",
    "src/ear_core/processing/declarations.py",
    "src/ear_core/processing/discovery.py",
    "src/ear_core/processing/grants.py",
    "src/ear_core/processing/history_query.py",
    "src/ear_core/processing/live_api.py",
    "src/ear_core/processing/live_context.py",
    "src/ear_core/processing/live_tasks.py",
    "src/ear_core/processing/outcomes.py",
    "src/ear_core/processing/registry.py",
    "src/ear_core/processing/runtime.py",
    "src/ear_core/processing/staging.py",
    "src/ear_core/processing/tasks.py",
    "src/ear_core/processing/worker.py",
    "src/ear_core/raw_data/__init__.py",
    "src/ear_core/raw_data/api.py",
    "src/ear_core/raw_data/models.py",
    "src/ear_core/raw_data/query.py",
    "src/ear_core/raw_data/storage.py",
    "src/ear_core/records/__init__.py",
    "src/ear_core/records/api.py",
    "src/ear_core/records/base.py",
    "src/ear_core/records/formats.py",
    "src/ear_core/records/models.py",
    "src/ear_core/records/storage.py",
    "src/ear_core/role_storage.py",
    "src/ear_core/server.py",
    "src/ear_core/sql/apps.sql",
    "src/ear_core/sql/processing.sql",
    "src/ear_core/sql/records.sql",
    "src/ear_core/sql/schema.sql",
    "src/ear_core/sql/settings.sql",
    "src/ear_core/sql/v4_apps.sql",
    "src/ear_core/tenon.py",
    "src/tenon_rpc.py",
)


def copy_files(source: Path, target: Path, files: tuple[str, ...]) -> None:
    for name in files:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, dest)


def _bundle_sdk(target: Path) -> None:
    # 从当前受锁定的安装包提取实现和许可证；不扫描 site-packages，也不依赖运行时联网。
    dist = importlib.metadata.distribution("tenon-module-sdk")
    files = dist.files or []
    (source,) = [f for f in files if str(f) == "tenon_sdk/__init__.py"]
    (license_file,) = [
        f for f in files if str(f).endswith(".dist-info/licenses/LICENSE")
    ]
    shutil.copyfile(source.locate(), target / "tenon_sdk.py")
    shutil.copyfile(license_file.locate(), target / "TENON-LICENSE")


def runner(target: Path, entry: str) -> None:
    _bundle_sdk(target)
    # 不 resolve venv 解释器；只有 Core 需要 site-packages。
    flags = "-B -E -s -u"
    runner = target / "run"
    runner.write_text(
        f'#!/bin/sh\ncd -- "${{0%/*}}" || exit 1\nexec {shlex.quote(sys.executable)} {flags} {entry}\n',
        encoding="utf-8",
    )
    runner.chmod(0o700)


def build(output: Path) -> None:
    """只交付 Core；无需任何功能模块的源码、配置或证明。"""
    output.mkdir(mode=0o700)
    core = output / "core"
    core.mkdir(mode=0o700)
    copy_files(ROOT, core, CORE_FILES)
    shutil.copyfile(ROOT / "package.toml", core / "package.toml")
    runner(core, "-m src.ear_core.tenon")


def main() -> None:
    parser = argparse.ArgumentParser(description="装配独立 Core", allow_abbrev=False)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)


if __name__ == "__main__":
    main()
