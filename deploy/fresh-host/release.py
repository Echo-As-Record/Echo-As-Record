"""Build the mapped executor from locked wheels on the target Linux system."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path

PACKAGES = (
    "ear-api",
    "ear-storage",
    "ear-llm-gateway",
    "ear-extraction",
    "ear-preprocess-recording",
)


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def scripts(repo):
    return sorted(
        p for p in (repo / "deploy/account-runtime").glob("*.py") if not p.name.startswith("test_")
    )


def signature(repo):
    return {
        str(p.relative_to(repo)): digest(p)
        for p in [repo / "uv.lock", repo / "pyproject.toml", *scripts(repo)]
    }


def verify_tree(root, files):
    seen = set()
    for p in root.rglob("*"):
        rel = p.relative_to(root).as_posix()
        i = p.lstat()
        row = files.get(rel)
        if i.st_uid != os.getuid():
            raise ValueError("release owner drift")
        if stat.S_ISDIR(i.st_mode):
            if stat.S_IMODE(i.st_mode) != 0o555:
                raise ValueError("release directory drift")
            continue
        if row is None:
            raise ValueError("unexpected release entry")
        if "link" in row:
            if not p.is_symlink() or os.readlink(p) != row["link"]:
                raise ValueError("release link drift")
        elif (
            not stat.S_ISREG(i.st_mode)
            or i.st_nlink != 1
            or stat.S_IMODE(i.st_mode) != row["mode"]
            or i.st_size != row["size"]
            or digest(p) != row["sha256"]
        ):
            raise ValueError("release file drift")
        seen.add(rel)
    if seen != set(files):
        raise ValueError("missing release entries")


def prepare(repo, state, run):
    """Called with the generation lock held by install.py; never adopt unsealed output."""
    release = state / "mapped-release"
    root = release / "rootfs"
    manifest = release / "rootfs.manifest.json"
    marker = release / "sealed.json"
    before = signature(repo)
    builder = repo / "deploy/account-runtime/build_mapped_bundle.py"
    python = run(["uv", "python", "find", "3.12"])
    source = run([python, "-IB", builder, "--repo", repo, "--print-source-hash"])
    expected: dict = dict(host_scripts=before, source=source)
    if not release.exists():
        release.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(dir=release) as tmp:
            # Only locked third-party runtime wheels; never copy the operator's venv or cache.
            temp = Path(tmp)
            req = temp / "requirements.txt"
            deps = temp / "deps"
            run(
                [
                    "uv",
                    "export",
                    "--project",
                    repo,
                    "--locked",
                    "--no-default-groups",
                    "--no-emit-workspace",
                    *[a for p in PACKAGES for a in ("--package", p)],
                    "--output-file",
                    req,
                ]
            )
            run(
                [
                    "uv",
                    "pip",
                    "install",
                    "--require-hashes",
                    "--only-binary",
                    ":all:",
                    "--python",
                    python,
                    "--target",
                    deps,
                    "--link-mode",
                    "copy",
                    "-r",
                    req,
                ]
            )
            run(
                [
                    python,
                    "-IB",
                    builder,
                    "--repo",
                    repo,
                    "--source-sha256",
                    source,
                    "--site-packages",
                    deps,
                    "--output",
                    root,
                ]
            )
        for p in scripts(repo):
            dst = release / "source" / p.relative_to(repo)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dst)
            dst.chmod(0o444)
        if before != signature(repo):
            raise ValueError("checkout changed during build")
        expected["manifest"] = digest(manifest)
        verify_tree(root, json.loads(manifest.read_bytes())["files"])
        with marker.open("x") as stream:
            json.dump(expected, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        if release.is_symlink() or not marker.is_file():
            raise ValueError("unsealed release: refusing to adopt partial install")
        found = json.loads(marker.read_bytes())
        expected["manifest"] = digest(manifest)
        if expected != found:
            raise ValueError("release differs from checked-out source or manifest")
        verify_tree(root, json.loads(manifest.read_bytes())["files"])
    copied_dir = release / "source/deploy/account-runtime"
    if set(x.name for x in copied_dir.iterdir()) != {p.name for p in scripts(repo)}:
        raise ValueError("unexpected or missing frozen host script")
    for p in scripts(repo):
        dst = release / "source" / p.relative_to(repo)
        if (
            dst != dst.resolve()
            or stat.S_IMODE(dst.stat().st_mode) != 0o444
            or digest(dst) != before[str(p.relative_to(repo))]
        ):
            raise ValueError("host runtime script drift")
    # Imports must work using *this* interpreter, not uv's development venv.
    probe = "import sys;sys.path.insert(0,sys.argv[1]);import octopus_mapped_runtime,psycopg,nats"
    run([root / "usr/bin/python3", "-IB", "-c", probe, release / "source/deploy/account-runtime"])
    return {
        "stage": "mapped-release-verified",
        "rootfs_manifest": expected["manifest"],
        "worker_admission": False,
    }
