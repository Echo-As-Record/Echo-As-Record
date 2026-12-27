"""兼容离线联调：使用装配时的解释器和 SDK；源码安装不经过此工具。"""

import argparse
import importlib.metadata
import re
import shlex
import shutil
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 只给离线入口和隔离探针复制运行时；源码入口、uv 和依赖清单由 Tenon 直接交付。
_MANIFEST = (ROOT / "package.toml").read_text(encoding="utf-8")
CORE_FILES = tuple(
    name
    for name in tomllib.loads(_MANIFEST)["package"]["files"]
    if name.startswith(("src/", "contracts/"))
)


def _offline_manifest() -> str:
    # 本仓库的 files 是多行数组。兼容旧宿主，不保留源码专用字段；格式变化时拒绝误删。
    text = re.sub(r"(?ms)^files = \[.*?^\]\n", "", _MANIFEST)
    text = re.sub(r"(?m)^startup_timeout_ms = [0-9]+\n", "", text)
    expected = tomllib.loads(_MANIFEST)
    del expected["package"]["files"]
    del expected["modules"][0]["startup_timeout_ms"]
    if tomllib.loads(text) != expected:
        raise ValueError("无法从根清单生成离线清单")
    return text


def copy_files(source: Path, target: Path, files: tuple[str, ...]) -> None:
    for name in files:
        if ".." in Path(name).parts or Path(name).is_absolute():
            raise ValueError(f"非法交付路径：{name}")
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
    (core / "package.toml").write_text(_offline_manifest(), encoding="utf-8")
    runner(core, "-m src.ear_core.tenon")


def main() -> None:
    parser = argparse.ArgumentParser(description="装配独立 Core", allow_abbrev=False)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)


if __name__ == "__main__":
    main()
