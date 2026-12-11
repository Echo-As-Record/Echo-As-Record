#!/usr/bin/env python3
"""Offline, bounded C32 Python rootfs builder; never deploys or starts services.

Run with the installed CPython to bundle (Linux CPython >=3.12). Supply a reviewed
checkout and curated, ABI-matching installed site-packages, NOT a container export,
venv root, volume or secret directory. Existing prod images are valid package
sources: copy ONLY their installed packages from a never-started, mount-free
container pinned by image ID. This tool itself never uses Docker, pip or network.

First --print-source-hash, review/freeze that source, then --source-sha256 HASH
--output NEW_PATH --site-packages PATH. Output must not exist. The source hash
covers the current worktree bytes, not HEAD. The sibling .manifest.json records
all input/output hashes, installed distribution versions and byte count. Review
it before capturing the launcher's immutable rootfs inode pin. No runtime .pth,
editable installs, host path links, credentials, config or model assets are copied.

This is a minimal Python/import/helper bundle, NOT full production acceptance:
no provider/model assets, API process, database, network policy or live bindings.
The operator must keep its host-owned contents immutable after sealing. Build
failure leaves only the new partial directory for inspection, never removes it.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

MIB = 1024 * 1024
SCRIPTS = (
    "account_model_policy.py",
    "clean_network_guard.py",
    "fresh_docker_target.py",
    "existing_accounts.py",
    "octopus_existing_runtime.py",
    "managed_directory_worker.py",
    "warm_mapped_helpers.py",
    "standby_db.py",
    "mapped_lane_layout.py",
    "mapped_purge.py",
    "mapped_extraction.py",
    "mapped_recording.py",
    "recording_slot.py",
    "fair_slot.py",
    "provision_accounts.py",
    "managed_module_tick.py",
    "provision_lane.py",
    "provision_lane_socket.py",
    "provision_local.py",
    "provision_materials.py",
    "octopus_mapped_worker.py",
    "octopus_mapped_services.py",
    "octopus_mapped_recording.py",
    "octopus_mapped_offline.py",
    "octopus_mapped_launcher.py",
)
SOURCE_SUFFIXES = {".py", ".json", ".sql", ".html", ".js", ".css", ".svg"}
SKIP_DIRS = {
    "__pycache__",
    "site-packages",
    "test",
    "tests",
    "idlelib",
    "tkinter",
    "ensurepip",
    "turtledemo",
}


def encoded(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def regular(path: Path) -> None:
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"not a canonical regular file: {path}")


def package_roots(repo: Path) -> list[Path]:
    """Bound input to explicitly registered workspace packages, including nested interfaces."""
    root_manifest = repo / "pyproject.toml"
    regular(root_manifest)
    members = tomllib.loads(root_manifest.read_text())["tool"]["uv"]["workspace"]["members"]
    roots = []
    for member in members:
        # Older reviewed releases put some packages under libs/. No recursive globs,
        # traversal, or other unlisted sources in a release rootfs.
        if not isinstance(member, str) or not re.fullmatch(
            r"(?:libs|modules)(?:/[a-zA-Z0-9_-]+)+", member
        ):
            raise ValueError("expected explicit source package under libs/ or modules/")
        root = repo / member
        regular(root / "pyproject.toml")
        roots.append(root)
    return roots


def extension_assets(modules: Path):
    """Stage root manifests or the explicit legacy Web layout, like the API wheel.

    Do not execute Python from the source being inspected or copy arbitrary
    module-local JSON (configs, credentials) into the public packaged catalog.
    """
    for category in ("collection", "preprocessing", "applications", "client_support"):
        for module in sorted((modules / category).glob("*")):
            if not module.is_dir() or not re.fullmatch(r"[a-z][a-z0-9_]{0,54}", module.name):
                continue
            manifests = [
                p
                for p in (module / "manifest.json", module / "web/manifest.json")
                if p.exists() or p.is_symlink()
            ]
            if not manifests:
                continue
            if len(manifests) != 1:
                raise ValueError("duplicate module manifest layouts")
            manifest = manifests[0]
            regular(manifest)
            if manifest.stat().st_size > 16 * 1024:
                raise ValueError("oversized module manifest")
            yield manifest
            settings = json.loads(manifest.read_bytes()).get("settings_file")
            if settings is not None:
                if (
                    not isinstance(settings, str)
                    or settings == "manifest.json"
                    or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}\.json", settings)
                ):
                    raise ValueError("unsafe module settings definition")
                definition = manifest.with_name(settings)
                regular(definition)
                if definition.stat().st_size > 16 * 1024:
                    raise ValueError("oversized module settings definition")
                yield definition
            for asset in sorted(manifest.parent.iterdir()):
                if re.fullmatch(r"[a-z][a-z0-9_-]{0,54}\.(js|css)", asset.name):
                    regular(asset)
                    yield asset


def source_plan(repo: Path, site: Path) -> dict[str, Path]:
    """Only runtime source subtrees/assets, never a whole checkout or test tree."""
    plan: dict[str, Path] = {}

    def add(source: Path, target: Path) -> None:
        regular(source)
        key = target.as_posix()
        if key in plan:
            raise ValueError(f"duplicate source destination: {key}")
        plan[key] = source

    # Include the independently packaged interfaces co-located with their owners.
    for root in package_roots(repo):
        src = root / "src"
        if not src.is_dir() or src.resolve(strict=True) != src:
            raise ValueError(f"missing canonical package source: {src}")
        for path in sorted(src.rglob("*")):
            relative = path.relative_to(src)
            if path.suffix in SOURCE_SUFFIXES and not set(relative.parts) & SKIP_DIRS:
                add(path, site / relative)
    for name in SCRIPTS:
        add(repo / "deploy/account-runtime" / name, Path("opt/ear-c32") / name)
    add(repo / "tools/mvp_worker.py", site / "tools/mvp_worker.py")
    add(repo / "tools/ear_recording_offline.py", Path("opt/ear-c32/ear_recording_offline.py"))
    for asset in extension_assets(repo / "modules"):
        add(asset, site / "ear_api/web_modules" / asset.relative_to(repo / "modules"))
    # Match API wheel destinations without executing code from the reviewed checkout.
    modules = repo / "modules"
    activity = modules / "applications/activity_notes/activity/manifest.json"
    manifests = [
        *sorted((modules / "core").glob("*/manifest.json")),
        *sorted((modules / "extraction").glob("*/manifest.json")),
    ]
    if activity.exists() or activity.is_symlink():
        manifests.append(activity)
    for manifest in manifests:
        add(manifest, site / "ear_api/internal_modules" / manifest.relative_to(modules))
    if not any(key.endswith("ear_api/account_directory.py") for key in plan):
        raise ValueError("missing API sources")
    return plan


def source_manifest(repo: Path, plan: dict[str, Path]) -> dict[str, str]:
    # Host supervisor/backend and fresh installer must also change the release
    # identity, even though they are not copied into the mapped rootfs.
    host = repo / "deploy/account-runtime"
    clean = repo / "deploy/clean-install"
    paths = {
        *plan.values(),
        repo / "pyproject.toml",
        repo / "uv.lock",
        *(root / "pyproject.toml" for root in package_roots(repo)),
        *(p for p in host.glob("*.py") if not p.name.startswith("test_")),
        *(p for p in clean.glob("*.py") if not p.name.startswith("test_")),
    }
    for path in paths:
        regular(path)
    return {str(p.relative_to(repo)): digest(p) for p in sorted(paths)}


def dependency_plan(roots: list[Path], site: Path) -> tuple[dict[str, Path], dict[str, str]]:
    """Copy installed RECORD-listed files; never execute .pth/editable hooks."""
    plan: dict[str, Path] = {}
    versions: dict[str, str] = {}
    for root in roots:
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("site-packages must be a canonical directory")
        for dist in importlib.metadata.distributions(path=[str(root)]):
            name = re.sub(r"[-_.]+", "-", dist.metadata["Name"]).lower()
            if name.startswith("ear-") or name == "echo-as-record":
                continue  # Always use pinned current worktree Ear code, not old image code.
            if name in versions:
                raise ValueError(f"duplicate distribution: {name}")
            versions[name] = dist.version
            if not dist.files:
                raise ValueError(f"distribution has no file list: {name}")
            for entry in dist.files:
                rel = Path(str(entry))
                if rel.is_absolute() or ".." in rel.parts:
                    continue  # Installed bin entrypoints are not package files.
                if (
                    "__pycache__" in rel.parts
                    or rel.suffix in {".pth", ".pyc"}
                    or rel.name in {"direct_url.json", "RECORD"}
                ):
                    continue
                abi = f".cpython-{sys.version_info.major}{sys.version_info.minor}-"
                if ".cpython-" in rel.name and abi not in rel.name:
                    raise ValueError(f"dependency Python ABI mismatch: {rel.name}")
                source = root / rel
                regular(source)
                key = (site / rel).as_posix()
                if key in plan and plan[key] != source:
                    raise ValueError(f"duplicate dependency destination: {key}")
                plan[key] = source
    if not versions:
        raise ValueError("no installed distributions found")
    return plan, dict(sorted(versions.items()))


def library_target(path: Path) -> str:
    text = str(path)
    for prefix in ("/lib/", "/lib64/"):
        if text.startswith(prefix):
            return "usr" + text
    if text.startswith("/usr/lib/") or text.startswith("/usr/lib64/"):
        return text.lstrip("/")
    # Python standalone builds may keep their own ELF libraries beside stdlib.
    if path.resolve().is_relative_to(Path(sys.base_prefix).resolve()):
        return "usr/lib/" + path.name
    raise ValueError(f"unsupported ELF library location: {path}")


def elf_libraries(plan: dict[str, Path]) -> None:
    """ldd is used ONLY on explicitly trusted installed binaries, never uploads."""
    queue = list(plan.values())
    seen: set[Path] = set()
    while queue:
        path = queue.pop().resolve(strict=True)
        if path in seen:
            continue
        seen.add(path)
        with path.open("rb") as stream:
            if stream.read(4) != b"\x7fELF":
                continue
        result = subprocess.run(
            ["/usr/bin/ldd", str(path)],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=15,
        )
        text = result.stdout + result.stderr
        if "not found" in text or result.returncode:
            raise ValueError(f"unresolved ELF dependencies: {path}")
        for line in text.splitlines():
            match = re.search(r"(?:=>\s+|^\s*)(/\S+)", line)
            if match:
                library = Path(match[1])
                source = library.resolve(strict=True)
                # Wheel-private libraries retain their RECORD-relative RPATH layout.
                if source in plan.values():
                    continue
                key = library_target(library)
                regular(source)
                if key in plan:
                    if digest(plan[key]) != digest(source):
                        raise ValueError(f"conflicting ELF library: {key}")
                else:
                    plan[key] = source
                    queue.append(source)


def no_acl(path: Path) -> None:
    if any(name.startswith("system.posix_acl_") for name in os.listxattr(path)):
        raise ValueError(f"ACL exception not allowed: {path}")


def build(repo: Path, roots: list[Path], output: Path, expected: str, max_bytes: int) -> dict:
    if (
        sys.platform != "linux"
        or sys.implementation.name != "cpython"
        or sys.version_info < (3, 12)
    ):
        raise ValueError("requires installed Linux CPython >=3.12")
    if os.getuid() != 1000 or os.getgid() != 1000:
        raise ValueError("build as launcher host UID/GID 1000, never root")
    if not output.is_absolute() or output.parent.resolve(strict=True) != output.parent:
        raise ValueError("output requires canonical existing parent")
    manifest_path = output.with_name(output.name + ".manifest.json")
    if os.path.lexists(output) or os.path.lexists(manifest_path):
        raise FileExistsError("output/manifest already exists; never overwrite")
    no_acl(output.parent)
    if max_bytes <= 0 or max_bytes > 1024 * MIB:
        raise ValueError("bundle budget must be between 1 byte and 1 GiB")
    if shutil.disk_usage(output.parent).free < max_bytes + 256 * MIB:
        raise ValueError("insufficient disk headroom")
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = Path(f"usr/lib/{version}/site-packages")
    sources = source_plan(repo, site)
    source_hashes = source_manifest(repo, sources)
    if hashlib.sha256(encoded(source_hashes)).hexdigest() != expected:
        raise ValueError("source hash mismatch; no output created")
    plan, versions = dependency_plan(roots, site)
    if plan.keys() & sources.keys():
        raise ValueError("dependencies overlap current source")
    plan.update(sources)
    stdlib = Path(sysconfig.get_path("stdlib")).resolve(strict=True)
    for path in sorted(stdlib.rglob("*")):
        rel = path.relative_to(stdlib)
        if (
            set(rel.parts) & SKIP_DIRS
            or path.suffix in {".pyc", ".a"}
            # CPython's build-only linker inputs are relocatable objects, not
            # executable dependencies (ldd rejects config-*/python.o on Debian).
            or (rel.parts[0].startswith("config-") and path.suffix == ".o")
            or path.name.startswith("_tkinter.")
        ):
            continue
        if path.is_file():
            regular(path)
            plan[(Path(f"usr/lib/{version}") / rel).as_posix()] = path
    plan[f"usr/bin/{version}"] = Path(sys.executable).resolve(strict=True)
    plan["usr/bin/sh"] = Path("/bin/sh").resolve(strict=True)
    elf_libraries(plan)
    total = sum(p.stat().st_size for p in plan.values())
    if total + MIB > max_bytes or len(plan) > 20000:
        raise ValueError("bundle exceeds byte/file budget")
    # Hash before copying; compare copied bytes to detect changes during the build.
    inputs = {key: digest(path) for key, path in sorted(plan.items())}
    if source_manifest(repo, sources) != source_hashes:
        raise ValueError("source changed during planning")
    output.mkdir(mode=0o755)
    for name in ("usr", "opt", "etc"):
        (output / name).mkdir(exist_ok=True)
    copied = 0
    for key, source in sorted(plan.items()):
        target = output / key
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as src, target.open("xb") as dst:
            while chunk := src.read(MIB):
                copied += len(chunk)
                if copied > max_bytes:
                    raise ValueError("input growth exceeds bundle byte budget")
                dst.write(chunk)
        if digest(target) != inputs[key]:
            raise ValueError(f"input changed while copying: {key}")
        target.chmod(0o555 if source.stat().st_mode & 0o111 else 0o444)
    (output / "usr/bin/python3").symlink_to(version)
    offline = output / "opt/ear-c32/offline"
    offline.mkdir(mode=0o755)
    offline.chmod(0o755)
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(output / "opt/ear-c32/octopus_mapped_offline.py"),
            "install-shims",
            str(offline),
        ],
        check=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    files = {}
    for path in sorted(output.rglob("*")):
        no_acl(path)
        key = path.relative_to(output).as_posix()
        if path.is_symlink():
            if key != "usr/bin/python3" or os.readlink(path) != version:
                raise ValueError("unexpected output symlink")
            files[key] = {"link": version}
        elif path.is_dir():
            path.chmod(0o555)
        elif path.is_file():
            path.chmod(0o555 if path.stat().st_mode & 0o111 else 0o444)
            files[key] = {
                "sha256": digest(path),
                "size": path.stat().st_size,
                "mode": stat.S_IMODE(path.stat().st_mode),
            }
        else:
            raise ValueError("non-regular output")
    output.chmod(0o755)  # Exact launcher rootfs contract, children remain sealed.
    no_acl(output)
    if source_manifest(repo, sources) != source_hashes:
        raise ValueError("source changed during build")
    result = {
        "version": 1,
        "python": sys.version,
        "runtime_python": "/usr/bin/python3",
        "source_sha256": expected,
        "source_files": source_hashes,
        "distributions": versions,
        "input_files": inputs,
        "files": files,
        "bytes": sum(row.get("size", 0) for row in files.values()),
    }
    with manifest_path.open("xb") as stream:
        stream.write(encoded(result))
    manifest_path.chmod(0o444)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--site-packages", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--source-sha256")
    parser.add_argument("--max-mib", type=int, default=384)
    parser.add_argument("--print-source-hash", action="store_true")
    args = parser.parse_args()
    repo = args.repo.resolve(strict=True)
    if args.print_source_hash:
        plan = source_plan(repo, Path("site"))
        print(hashlib.sha256(encoded(source_manifest(repo, plan))).hexdigest())
        return 0
    if args.output is None or not args.source_sha256 or not args.site_packages:
        parser.error("build requires --output, --source-sha256 and --site-packages")
    result = build(repo, args.site_packages, args.output, args.source_sha256, args.max_mib * MIB)
    print(
        json.dumps(
            {
                "bytes": result["bytes"],
                "files": len(result["files"]),
                "source_sha256": result["source_sha256"],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
