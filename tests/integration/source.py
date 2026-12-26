"""在独立 Tenon 根检查受信检出的源码交付与冷缓存预热；不启动 Core。"""

import argparse
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.integration.tenon import CORE, ROOT_DIR, install


def install_source(binary: Path, root: Path) -> Path:
    install([str(binary), "--root", str(root)], ROOT_DIR)
    (program,) = (root / "packages/ear.core").iterdir()
    manifest = tomllib.loads((ROOT_DIR / "package.toml").read_text())
    expected = {Path("package.toml")}
    for name in manifest["package"]["files"]:
        path = ROOT_DIR / name
        if path.is_dir():
            expected.update(
                p.relative_to(ROOT_DIR) for p in path.rglob("*") if p.is_file()
            )
        else:
            expected.add(Path(name))
    actual = {p.relative_to(program) for p in program.rglob("*") if p.is_file()}
    assert actual == expected, actual ^ expected
    assert not program.stat().st_mode & 0o222
    for name in expected:
        assert (program / name).read_bytes() == (ROOT_DIR / name).read_bytes(), name

    return program


def prewarm(program: Path, root: Path) -> None:
    cache = root / "cache" / CORE
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {"TENON_MODULE_CACHE": str(cache)}
    output = subprocess.check_output(
        ["./run", "--prewarm"], cwd=program, env=env, timeout=300
    )
    assert not output, "stdout 只用于模块协议"
    probe = """
import sys
from pathlib import Path
import tenon_sdk
from src.ear_core import tenon
assert Path(tenon.__file__).resolve().is_relative_to(Path.cwd())
assert Path(tenon_sdk.__file__).resolve().is_relative_to(Path(sys.prefix))
"""
    subprocess.run(
        [cache / "venv/bin/python", "-EBs", "-c", probe],
        cwd=program,
        env=env,
        check=True,
        timeout=20,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--tenon", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        prewarm(install_source(args.tenon, root), root)
