"""Maintainer build: give BuildKit only the locked SDK package, never the clone or credentials."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

PIN = "2ebfac12b6b193386735c97dd2373595a72259fb"
TREE = "ae384a9c076c249004c4dfc84ce063f5e6bf84c0"


def sdk_archive(clone: Path, output: Path) -> str:
    """Export tracked files only, without working-tree modifications or Git metadata."""

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "--no-replace-objects", "-C", str(clone), *args])

    tree = git("rev-parse", "--verify", f"{PIN}:examples/pc").decode().strip()
    if tree != TREE:
        raise ValueError("EarLink package tree does not match the reviewed pin")
    files = git("ls-tree", "-rz", tree).split(b"\0")
    with (
        output.open("xb") as stream,
        tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        for row in files:
            if not row:
                continue
            meta, name = row.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            path = PurePosixPath(name.decode())
            if (
                kind != "blob"
                or mode not in ("100644", "100755")
                or path.is_absolute()
                or any(k in (".git", "..") for k in path.parts)
            ):
                raise ValueError("unexpected file in pinned SDK tree")
            data = git("cat-file", "blob", oid)
            # Object corruption/replacement must not affect the validated archive.
            if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != oid:
                raise ValueError("SDK object digest mismatch")
            entry = tarfile.TarInfo(path.as_posix())
            entry.size = len(data)
            entry.mode = int(mode[-3:], 8)
            tar.addfile(entry, io.BytesIO(data))
    with output.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--earlink-checkout",
        type=Path,
        required=True,
        help="authorized clone containing the locked commit; HEAD may differ",
    )
    p.add_argument(
        "--iidfile",
        type=Path,
        required=True,
        help="new file in a trusted directory for the immutable image ID",
    )
    p.add_argument("--docker", default="docker")
    p.add_argument("--docker-host", required=True, help="explicit local Unix Docker endpoint")
    args = p.parse_args()
    iid = args.iidfile.absolute()
    if iid.exists() or iid.is_symlink() or iid.parent.resolve(strict=True) != iid.parent:
        p.error("new iidfile under an existing physical directory required")
    if not args.docker_host.startswith("unix:///"):
        p.error("local Unix Docker endpoint required")
    repo = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="ear-sdk-build-") as tmp:
        private = Path(tmp) / "package.tar"
        digest = sdk_archive(args.earlink_checkout, private)
        if digest != ARCHIVE_SHA256:
            raise ValueError("SDK archive digest mismatch")
        command = [args.docker, "--host", args.docker_host]
        build_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"DOCKER_CONTEXT", "DOCKER_HOST", "BUILDX_BUILDER", "BUILDKIT_HOST"}
        }
        subprocess.run(
            [
                *command,
                "buildx",
                "build",
                "--builder",
                "default",
                "--load",
                "--platform",
                "linux/amd64",
                "--secret",
                f"id=earlink_sdk,src={private}",
                "--iidfile",
                str(iid),
                "-f",
                str(repo / "deploy/Dockerfile.device-exchange"),
                str(repo),
            ],
            env=build_env,
            check=True,
        )


ARCHIVE_SHA256 = "1405579ea27069853883be1dab698741a66ca6eaa65c278cfdf97c97c05c2230"

if __name__ == "__main__":
    os.umask(0o077)
    main()
