"""Maintainer-only build of a local portable device image, never a runtime installer."""

import argparse
import os
import runpy
import subprocess
import tempfile
from pathlib import Path

# Extend the actual, reviewed SDK recipe, not a fork with independent SDK pins.
# The launcher runs in isolated Python mode, so install it in the worker venv.
_PORTABLE = b"""
FROM runtime AS portable-devices
COPY --chmod=0555 deploy/portable/devices.py \
    /app/.venv/lib/python3.12/site-packages/portable/devices.py
RUN --network=none /app/.venv/bin/python -IB -c 'import portable.devices'
ENTRYPOINT ["/app/.venv/bin/python", "-IB", "-m", "portable.devices"]
CMD ["/state/data"]
"""


def build(repo: Path, checkout: Path, host: str, iid: Path) -> None:
    if not host.startswith("unix:///"):
        raise ValueError("local Unix Docker endpoint required")
    if iid.exists() or iid.is_symlink() or iid.parent.resolve(strict=True) != iid.parent:
        raise ValueError("new iidfile under an existing physical directory required")
    source = runpy.run_path(str(repo / "deploy/fresh-host/build_device_image.py"))
    recipe = (repo / "deploy/Dockerfile.device-exchange").read_bytes() + _PORTABLE
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "DOCKER_CONFIG", "BUILDX_CONFIG", "TMPDIR"}
    }
    with tempfile.TemporaryDirectory(prefix="ear-portable-sdk-") as tmp:
        archive = Path(tmp) / "package.tar"
        if source["sdk_archive"](checkout, archive) != source["ARCHIVE_SHA256"]:
            raise ValueError("SDK archive digest mismatch")
        subprocess.run(
            [
                "docker",
                "--host",
                host,
                "buildx",
                "build",
                "--builder",
                "default",
                "--load",
                "--platform",
                "linux/amd64",
                "--secret",
                f"id=earlink_sdk,src={archive}",
                "--iidfile",
                str(iid),
                "-f",
                "-",
                str(repo),
            ],
            input=recipe,
            env=env,
            check=True,
        )


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--earlink-checkout", type=Path, required=True)
    parser.add_argument("--docker-host", required=True)
    parser.add_argument("--iidfile", type=Path, required=True)
    args = parser.parse_args()
    build(
        Path(__file__).resolve().parents[2],
        args.earlink_checkout,
        args.docker_host,
        args.iidfile.absolute(),
    )
