"""联调只安装受信的源码根；预热模块缓存，不生成中间包。"""

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

CORE = "eupho.core.main"
ROOT_DIR = Path(__file__).resolve().parents[2]


def sdk_probe(folder: Path, script: str) -> None:
    """合成探针使用测试环境锁定的 SDK，不复制或打包 Core。"""
    entry = folder / "run"
    entry.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -IBu {shlex.quote(script)}\n"
    )
    entry.chmod(0o700)


def init_runtime(binary: Path, root: Path) -> list[str]:
    """每个临时运行根只初始化一次；卸载重装沿用原来的根。"""
    cli = [str(binary), "--root", str(root)]
    subprocess.run([*cli, "init"], check=True, timeout=15, stdout=subprocess.DEVNULL)
    return cli


def install(cli: list[str], package: Path) -> None:
    # 仅用于本仓受信源码和合成夹具，不代替对外部软件包的审批。
    report = subprocess.check_output(
        [*cli, "inspect", str(package)], text=True, timeout=15
    )
    (fingerprint,) = re.findall(
        r"^fingerprint=(sha256-v1:[a-f0-9]{64})$", report, re.MULTILINE
    )
    subprocess.run(
        [
            *cli,
            "install",
            str(package),
            "--yes",
            "--expected-fingerprint",
            fingerprint,
        ],
        check=True,
        timeout=15,
        stdout=subprocess.DEVNULL,
    )


def install_core(cli: list[str], root: Path) -> None:
    install(cli, ROOT_DIR)
    (program,) = (root / "packages/eupho.core").iterdir()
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

    prewarm(program, root)


def seed_postgres(downloads: Path, cache: Path) -> None:
    (cache / "postgresql").mkdir(mode=0o700)
    for archive in (downloads / "postgresql").glob("*.jar"):
        shutil.copyfile(archive, cache / "postgresql" / archive.name)


def prewarm(program: Path, root: Path) -> None:
    cache = root / "cache" / CORE
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 可选：重复联调只复用受信的下载材料，不复制解释器、虚拟环境或已展开的 PG。
    if seed := os.environ.get("EUPHO_TEST_SEED"):
        downloads = Path(seed).resolve(strict=True)
        shutil.copytree(downloads / "uv-cache", cache / "uv-cache", symlinks=True)
        seed_postgres(downloads, cache)
    env = {"TENON_MODULE_CACHE": str(cache)}
    # 只有管理员预热本仓 Core 可以使用显式 HTTPS 代理，不能传给待验收模块。
    warm_env = env.copy()
    if proxy := os.environ.get("HTTPS_PROXY"):
        warm_env["HTTPS_PROXY"] = proxy
    output = subprocess.check_output(
        ["./run", "--prewarm"],
        cwd=program,
        env=warm_env,
        stdin=subprocess.DEVNULL,
        timeout=300,
    )
    assert not output, "stdout 只用于模块协议"
    # 第二次禁止 uv 联网，并让下载器使用不可达代理，复用完整缓存。
    assert not subprocess.check_output(
        ["./run", "--prewarm"],
        cwd=program,
        stdin=subprocess.DEVNULL,
        timeout=30,
        env=env | {"UV_OFFLINE": "1", "HTTPS_PROXY": "http://127.0.0.1:1"},
    )
    probe = """
import sys
from pathlib import Path
import tenon_sdk
from src import tenon_rpc
from src.eupho_core import database, server, tenon
for module in (database, server, tenon, tenon_rpc):
    assert Path(module.__file__).resolve().is_relative_to(Path.cwd())
assert not hasattr(server, 'app')
assert '/info' in server.create_app(None).openapi()['paths']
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
        install_core(init_runtime(args.tenon, root), root)
