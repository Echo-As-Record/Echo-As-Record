"""Build-time only. Assemble a relocatable, network-free module inside the release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def check_host(cuda: bool) -> None:
    machine = platform.machine()
    if sys.platform != "linux" or machine not in ("x86_64", "aarch64") or sys.byteorder != "little":
        raise RuntimeError("Linux x86_64 or aarch64 required")
    if cuda and machine != "x86_64":
        raise RuntimeError("ARM64 recording releases are CPU only")


def interpreter(root: Path) -> None:
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("build with the release Python 3.12")
    base = Path(sys.base_prefix)
    (root / "python/bin").mkdir(parents=True)
    shutil.copy2(base / "bin/python3.12", root / "python/bin/python3.12")
    shutil.copytree(
        base / "lib/python3.12",
        root / "python/lib/python3.12",
        ignore=shutil.ignore_patterns("site-packages", "ensurepip", "__pycache__", "*.pyc", "test"),
    )
    for lib in (base / "lib").glob("libpython3.12.so*"):
        shutil.copy2(lib, root / "python/lib" / lib.name)
    if (base / "share/licenses").is_dir():
        shutil.copytree(base / "share/licenses", root / "python/share/licenses")


def seal(bundle: Path, root: Path, *, cuda: bool) -> None:
    check_host(cuda)
    isolated = root / "isolated"
    isolated.mkdir()
    subprocess.run(
        ["gcc", "-O2", "-static", HERE / "isolate.c", "-o", isolated / "recognize"], check=True
    )
    for name in ("ffmpeg", "ffprobe"):
        shutil.copy2(isolated / "recognize", isolated / name)
    manifest = {}
    # Builders run as root in Docker but the shipped service must not. Only public
    # release assets live here, never credentials, account state or runtime caches.
    root.chmod(0o755)
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("special file in recording release")
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        if path.is_file():
            with path.open("rb") as f:
                manifest[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    f, "sha256"
                ).hexdigest()
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    (root / "inventory.json").write_bytes(raw)
    grant = {
        "accept_new": True,
        "services": {"storage.recording_publish": 1, "material.recording_audio": 1},
        "materials": "if_installed",
        "options": {"sha256": hashlib.sha256(raw).hexdigest(), "cuda": cuda},
    }
    with (bundle / "module-grants.json").open("x") as f:
        json.dump({"version": 2, "modules": {"recording_upload": grant}}, f)


def build(bundle: Path, *, cuda: bool) -> None:
    check_host(cuda)
    root = bundle.resolve() / "runtimes/recording_upload"
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        decoder = Path(temp) / "decoder"
        for tool, dest, flags in (
            ("build_decoder.py", decoder, []),
            ("build_models.py", root, ["--cuda"] if cuda else []),
        ):
            subprocess.run(
                [sys.executable, "-B", HERE / tool, "--output", dest, *flags], check=True
            )
        for name in ("bin", "share"):
            shutil.copytree(decoder / name, root / name, dirs_exist_ok=True)
    interpreter(root)
    seal(bundle, root, cuda=cuda)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--cuda", action="store_true")
    args = parser.parse_args()
    os.umask(0o022)
    build(args.bundle, cuda=args.cuda)
