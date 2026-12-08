#!/usr/bin/env python3
"""Read-only fresh offline bundle inventory. Never enables/starts GPU or a daemon.

A profile names an independently reviewed, immutable bundle; a label alone is
not evidence of what's mounted on the target or exclusive authority to run it.
See recording-profile.md. Run unprivileged on a dedicated frozen asset staging
root, never on production data, a home, a credential store or a mutable cache.
"""

import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import TypedDict

MOSS = "e8681d68e7042738ffca8ac8212bc8fcb1131ab8"
ECAPA = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"
DIRS = {
    "source": "/source",
    "pydeps": "/assets/pydeps",
    "moss": "/assets/moss",
    "ecapa": "/assets/ecapa",
}
FILES = {
    "Cnn14_DecisionLevelMax.pth": "/assets/panns/Cnn14_DecisionLevelMax.pth",
    "class_labels_indices.csv": "/assets/panns/class_labels_indices.csv",
    "libcuda.so.1": "/usr/lib/x86_64-linux-gnu/libcuda.so.1",
    "libnvidia-ptxjitcompiler.so.1": "/usr/lib/x86_64-linux-gnu/libnvidia-ptxjitcompiler.so.1",
}


def require(ok):
    if not ok:
        raise ValueError("unapproved or unstable offline bundle")


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_uid,
        info.st_gid,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def secure(info):
    require(info.st_uid in {0, os.geteuid()} and not info.st_mode & 0o022)


def asset_digest(path, *, directory):
    # Role-local relative symlinks are necessary for HF snapshot -> blobs.
    # Hash the link name/target and separately hash ALL entries in this tree.
    # Never traverse symlink directories, follow external links, open a device,
    # load a model, import .py/.pth, or include absolute staging paths in identity.
    require(path.is_absolute() and path.resolve(strict=True) == path)
    root_dev = path.stat().st_dev
    inventory = hashlib.sha256()
    count = 0
    total = 0

    def add(p, depth):
        nonlocal count, total
        require(depth <= 80 and count < 250000)
        count += 1
        before = p.lstat()
        require(before.st_dev == root_dev)
        mode = before.st_mode
        name = p.relative_to(path).as_posix()
        if stat.S_ISLNK(mode):
            target = os.readlink(p)
            require(
                not os.path.isabs(target)
                and p.resolve(strict=True).is_relative_to(path)
                and p.resolve(strict=True).is_file()
            )
            item = ["symlink", name, target]
        elif stat.S_ISDIR(mode):
            secure(before)
            item = ["dir", name, stat.S_IMODE(mode)]
            for c in sorted(p.iterdir()):
                add(c, depth + 1)
        else:
            secure(before)
            total += before.st_size
            require(
                stat.S_ISREG(mode)
                and before.st_nlink == 1
                and before.st_size <= 16 << 30
                and total <= 64 << 30
            )
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as f:
                require(stamp(os.fstat(fd)) == stamp(before))
                value = hashlib.file_digest(f, "sha256").hexdigest()
                require(stamp(os.fstat(fd)) == stamp(before))
            item = ["file", name, stat.S_IMODE(mode), before.st_size, value]
        require(stamp(p.lstat()) == stamp(before))
        inventory.update(encoded(item) + b"\n")

    require(stat.S_ISDIR(path.lstat().st_mode) if directory else stat.S_ISREG(path.lstat().st_mode))
    add(path, 0)
    require(not directory or count > 1)
    return inventory.hexdigest()


class Basis(TypedDict):
    schema: str
    decode_image: str
    recognize_image: str
    placement: list[str]
    assets: dict[str, str]


class Profile(TypedDict):
    basis: Basis
    basis_sha256: str
    model_profile: str
    adapter_version: str
    decode_args: list[str]
    recognize_args: list[str]
    reviewed_digest_matched: bool
    live_proof: bool
    dispatch_authorized: bool


def profile(root, decode_image, recognize_image, expected=None) -> Profile:
    require(root.is_absolute() and root.resolve(strict=True) == root and os.geteuid() != 0)
    secure(root.stat())
    require(set(os.listdir(root)) == set(DIRS) | set(FILES))
    require(all(re.fullmatch(r"sha256:[0-9a-f]{64}", v) for v in (decode_image, recognize_image)))
    require(decode_image != recognize_image)
    for role, snapshot in [("moss", MOSS), ("ecapa", ECAPA)]:
        entry = root / role / "snapshots" / snapshot
        require(entry.resolve(strict=True) == entry and entry.is_dir() and any(entry.iterdir()))
    basis = Basis(
        schema="ear-fresh-offline-profile/v1",
        decode_image=decode_image,
        recognize_image=recognize_image,
        placement=["cuda", "cpu", "cpu"],
        assets={
            target: asset_digest(root / name, directory=name in DIRS)
            for name, target in (DIRS | FILES).items()
        },
    )
    sha = hashlib.sha256(encoded(basis)).hexdigest()
    model = "bundle-" + sha
    if expected is not None:
        require(re.fullmatch("[0-9a-f]{64}", expected) and expected == sha)
    return Profile(
        basis=basis,
        basis_sha256=sha,
        model_profile=model,
        adapter_version="ear-native/0.1.0+" + model,
        decode_args=["decode", "--peer-uid", "10001"],
        recognize_args=["recognize", "--model-profile", model, "--peer-uid", "10001"],
        reviewed_digest_matched=expected is not None,
        live_proof=False,
        dispatch_authorized=False,
    )


def _ancestors(path):
    require(path.anchor == "/" and path.resolve(strict=True) == path)
    for parent in path.parents:
        info = parent.lstat()
        require(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid in {0, os.geteuid()}
            and (not info.st_mode & 0o022 or (info.st_uid == 0 and info.st_mode & stat.S_ISVTX))
        )


def _contract(path):
    _ancestors(path)
    parent = path.parent.stat()
    require(parent.st_uid in {0, os.geteuid()} and stat.S_IMODE(parent.st_mode) == 0o700)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        before = os.fstat(fd)
        require(
            stat.S_ISREG(before.st_mode)
            and before.st_uid in {0, os.geteuid()}
            and stat.S_IMODE(before.st_mode) == 0o600
            and before.st_nlink == 1
            and 0 < before.st_size <= 4096
        )

        def unique(pairs):
            require(len(dict(pairs)) == len(pairs))
            return dict(pairs)

        raw = f.read(4097)
        require(
            len(raw) == before.st_size
            and stamp(before) == stamp(os.fstat(fd)) == stamp(path.lstat())
        )
        data = json.loads(raw, object_pairs_hook=unique)
    require(
        isinstance(data, dict)
        and set(data) == {"assets", "decode_image", "recognize_image", "expected_basis_sha256"}
        and all(isinstance(v, str) for v in data.values())
        and re.fullmatch("[0-9a-f]{64}", data["expected_basis_sha256"])
    )
    return data


def reviewed_recording(contract_path, docker):
    """Load trusted inputs with pinned rootless local CLI callback; no run/pull/GPU."""
    data = _contract(contract_path)
    root = Path(data["assets"])
    _ancestors(root)
    expected = data["expected_basis_sha256"]
    checked = profile(root, data["decode_image"], data["recognize_image"], expected)
    # Request a fixed projection, not full inspect (image config can contain secrets).
    fields = ("Id", "Os", "Architecture", "Config.User", "Config.Entrypoint", "Config.Cmd")
    template = "{{println}}".join("{{json ." + k + "}}" for k in fields)
    exe = [
        "/usr/local/bin/python3",
        "-I",
        "-S",
        "-B",
        "/opt/ear-offline/ear_recording_offline.py",
        "server",
    ]
    for role in ("decode", "recognize"):
        image = data[role + "_image"]
        raw = docker("image", "inspect", "--format", template, image)
        require(
            len(raw) <= 4096
            and [json.loads(line) for line in raw.splitlines()]
            == [image, "linux", "amd64", "0:0", exe, [role]]
        )
    # Detect a replaced approval during inspect; asset staging must remain frozen.
    require(data == _contract(contract_path))
    shims = "/opt/ear-c32/offline/"
    return dict(
        adapter_version=checked["adapter_version"],
        launcher_argv=[shims + "recognize"],
        ffmpeg_path=shims + "ffmpeg",
        ffprobe_path=shims + "ffprobe",
    )


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--assets", type=Path, required=True)
    p.add_argument("--decode-image", required=True)
    p.add_argument("--recognize-image", required=True)
    p.add_argument("--expected-basis-sha256")
    a = p.parse_args()
    print(
        json.dumps(
            profile(a.assets, a.decode_image, a.recognize_image, a.expected_basis_sha256), indent=2
        )
    )


if __name__ == "__main__":
    main()
