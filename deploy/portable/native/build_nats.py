"""Install only the pinned upstream Linux broker and its license, at build time."""

from __future__ import annotations

import hashlib
import platform
import shutil
import subprocess
import tarfile
from pathlib import Path

VERSION = "2.11.15"
ARTIFACTS = {
    "x86_64": ("amd64", "7035d70262d1ce85d0f58df6530be3eab16c7ebe0eaa4d48868460c796e87cb4"),
    "aarch64": ("arm64", "0745274620731eab1a6463609f8291589e5a408356411e7dc89cf4bd5747684e"),
}


def install_nats(archive: Path, release: Path) -> None:
    machine = platform.machine()
    if machine not in ARTIFACTS:
        raise ValueError("unsupported NATS architecture")
    arch, digest = ARTIFACTS[machine]
    with archive.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != digest:
            raise ValueError("wrong NATS server archive")
        src.seek(0)
        dest = release / "nats"
        dest.mkdir()
        with tarfile.open(fileobj=src, mode="r:gz") as tar:
            for name in ("LICENSE", "nats-server"):
                item = tar.getmember(f"nats-server-v{VERSION}-linux-{arch}/{name}")
                if not item.isreg():
                    raise ValueError("unexpected NATS archive layout")
                content = tar.extractfile(item)
                if content is None:
                    raise ValueError("missing NATS release member")
                with content, (dest / name).open("xb") as out:
                    shutil.copyfileobj(content, out)
        broker = dest / "nats-server"
        broker.chmod(0o755)
        if (
            subprocess.check_output([broker, "--version"], text=True, env={"PATH": ""}).strip()
            != f"nats-server: v{VERSION}"
        ):
            raise ValueError("bundled NATS server version mismatch")
