"""只放行 uv 0.13.6 的两份官方 Linux 归档；不执行下载的程序。"""

import hashlib
import tarfile
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "vendor"
PINS = {
    "aarch64": "819692e404d23e5aae6bc44c0e260f1f5492fd1910ab4693b2c650f926dbe800",
    "x86_64": "5d61f26b6c7213779eda90edc6971ea6b0b796bfb8d49a574c8ad69b59838548",
}


def verify(arch: str, expected: str) -> None:
    name = f"uv-{arch}-unknown-linux-musl"
    archive = VENDOR / f"{name}.tar.gz"
    if archive.is_symlink() or not archive.is_file():
        raise ValueError(f"缺少普通文件：{archive.name}")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError(f"与上游发行物不一致：{archive.name}")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:gz") as tar:
            member = tar.extractfile(f"{name}/uv")
            if member is None:
                raise ValueError("归档缺少 uv")
            with member:
                h = hashlib.sha256()
                while chunk := member.read(1024 * 1024):
                    h.update(chunk)
                binary = h.hexdigest()
    if (
        VENDOR / f"{arch}.archive.sha256"
    ).read_text() != f"{expected}  {archive.name}\n":
        raise ValueError("归档校验表与审批不一致")
    if (
        VENDOR / f"{arch}.binary.sha256"
    ).read_text() != f"{binary}  uv-0.13.6-{arch}\n":
        raise ValueError("可执行文件校验表与归档不一致")


if __name__ == "__main__":
    for platform, digest in PINS.items():
        verify(platform, digest)
