"""Networked build step, never an inference entry point. Run in a trusted staging tree."""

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
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
HF = "https://huggingface.co/"


def fetch(path: Path, *, size: int, sha256: str, url: str) -> bool:
    """Return whether a transport fallback was needed. Never accept an alternate digest."""
    urls = [url]
    if url.startswith(HF):
        urls.append(url.replace(HF, "https://hf-mirror.com/", 1))
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("xb") as target:
        for candidate in urls:
            digest = hashlib.sha256()
            target.seek(0)
            target.truncate()
            try:
                request = Request(candidate, headers={"User-Agent": "EAR-model-builder/1.0"})
                with urlopen(request, timeout=60) as source:
                    if not source.geturl().startswith("https://"):
                        raise ValueError("insecure asset redirect")
                    while chunk := source.read(1024 * 1024):
                        if target.tell() + len(chunk) > size:
                            raise ValueError("oversize asset")
                        target.write(chunk)
                        digest.update(chunk)
            except (OSError, HTTPException):
                if candidate == urls[-1]:
                    raise RuntimeError(f"download failed: {path.name}") from None
                continue
            if target.tell() != size or digest.hexdigest() != sha256:
                raise ValueError(f"incorrect asset: {path.name}")
            return candidate != url
    raise RuntimeError("no asset source")


def expand_weights(source: Path, destination: Path) -> None:
    """Widen the verified BF16 snapshot once, so FP32 pages stay file-backed at runtime."""
    with source.open("rb") as src, destination.open("xb") as dst:
        length = int.from_bytes(src.read(8), "little")
        if not 0 < length <= 1 << 20:
            raise ValueError("invalid tensor header")
        header = json.loads(src.read(length))
        for key, tensor in header.items():
            if key == "__metadata__":
                continue
            if tensor["dtype"] != "BF16":
                raise ValueError("unexpected MOSS precision")
            tensor["dtype"] = "F32"
            tensor["data_offsets"] = [2 * n for n in tensor["data_offsets"]]
        raw = json.dumps(header, separators=(",", ":")).encode()
        raw += b" " * (-len(raw) % 8)
        dst.write(len(raw).to_bytes(8, "little"))
        dst.write(raw)
        # Little-endian BF16 holds exactly the high half of the IEEE FP32 bits.
        while block := src.read(1 << 20):
            wide = bytearray(len(block) * 2)
            wide[2::4], wide[3::4] = block[0::2], block[1::2]
            dst.write(wide)


def model_lock(cuda: bool) -> Path:
    machine = platform.machine()
    if sys.platform != "linux" or machine not in ("x86_64", "aarch64"):
        raise RuntimeError("Linux x86_64 or aarch64 required")
    if machine == "aarch64":
        if cuda:
            raise RuntimeError("ARM64 recording releases are CPU only")
        return HERE / "cpu-aarch64.txt"
    return HERE / ("cu126.txt" if cuda else "cpu.txt")


def install(target: Path, cuda: bool) -> None:
    lock = model_lock(cuda)
    subprocess.run(
        [
            "uv",
            "--no-config",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--target",
            str(target),
            "--only-binary",
            ":all:",
            "--require-hashes",
            "--link-mode",
            "copy",
            "--default-index",
            "https://pypi.org/simple",
            "-r",
            str(lock),
        ],
        env={k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_"))},
        check=True,
    )


def build(output: Path, cuda: bool, *, mirror: bool = False) -> None:
    model_lock(cuda)  # Reject unsupported placements before fetching any assets.
    if sys.version_info[:2] != (3, 12) or sys.byteorder != "little":
        raise RuntimeError("little-endian Python 3.12 required")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    targets = ("models", "packages", "recognize.py")
    if output.is_symlink() or any(os.path.lexists(output / name) for name in targets):
        raise ValueError("refusing to replace an existing runtime")
    with tempfile.TemporaryDirectory(dir=output) as directory:
        stage = Path(directory)
        models = stage / "models"
        models.mkdir()
        for entry in json.loads((HERE / "assets.json").read_bytes()):
            path = Path(entry.pop("path"))
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("invalid asset path")
            if mirror:
                entry["url"] = entry["url"].replace(HF, "https://hf-mirror.com/", 1)
            asset = models / path
            if path.suffix == ".safetensors":
                asset = stage / "original.bf16"
            if fetch(asset, **entry):
                mirror = True
            if asset.parent == stage:
                (models / path).parent.mkdir(exist_ok=True, parents=True)
                expand_weights(asset, models / path)
        shutil.copyfile(HERE / "NOTICE.txt", models / "NOTICE.txt")
        install(stage / "packages", cuda)
        shutil.copyfile(HERE / "recognize.py", stage / "recognize.py")
        for item in stage.rglob("*"):
            if item.is_symlink() or not (item.is_dir() or item.is_file()):
                raise ValueError("unexpected runtime file")
            if item.stat().st_mode & 0o022:
                item.chmod(item.stat().st_mode & 0o755)
        # The surrounding release is staged exclusively. Publish the entry point last.
        for name in targets:
            (stage / name).rename(output / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--cuda", action="store_true")
    parser.add_argument("--hf-mirror", action="store_true", help="use hf-mirror.com directly")
    args = parser.parse_args()
    build(args.output, args.cuda, mirror=args.hf_mirror)
