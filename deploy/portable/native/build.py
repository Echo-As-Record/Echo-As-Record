"""Maintainer-side Linux/glibc release builder. Never called on application startup."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PBS = {
    "x86_64": "72748da13197c1fb161e3afeef20a6a385ff24f2165e6e2758e47008e7faba4c",
    "aarch64": "577b4bec0793ad1ff0cbff9adbd0df078eddde38a4c41bf5d83ad381a85ee39d",
}
PYTHON = "python/bin/python3.12"
LIB = Path("lib/python3.12/site-packages")


def native_target(recording_runtime=None):
    machine = platform.machine()
    if platform.system() != "Linux" or machine not in PBS:
        raise ValueError("requires a native Linux x86_64 or aarch64 build host")
    if machine == "aarch64" and recording_runtime == "cuda":
        raise ValueError("ARM64 recording requires the CPU runtime or restricted Ascend")
    if recording_runtime == "npu" and machine != "aarch64":
        raise ValueError("Ascend requires native ARM64")
    return machine


def unpack_python(archive, destination):
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != PBS[native_target()]:
            raise ValueError("wrong standalone Python artifact (see native README)")
        f.seek(0)
        with tarfile.open(fileobj=f, mode="r:gz") as tar:
            for item in tar:
                # No host Python, installer, developer headers or scripts with build-time shebangs.
                name = Path(item.name)
                if not (
                    name.as_posix() == PYTHON
                    or name.is_relative_to("python/share/licenses")
                    or name.is_relative_to("python/lib")
                ):
                    continue
                if (
                    name.is_relative_to(Path("python") / LIB)
                    or "ensurepip" in name.parts
                    or "__pycache__" in name.parts
                ):
                    continue
                tar.extract(item, destination, filter="data")


def install_packages(
    python,
    venv,
    target,
    *,
    sdk=None,
    core_only=False,
    recording_only=False,
    material_source=False,
    separate_reader=False,
    separate_activity=False,
):
    package = ["--package", "ear-api"]
    if core_only and recording_only:
        raise ValueError("choose one module set")
    if not core_only:
        package.extend(["--extra", "recording" if recording_only else "stock"])
    # Keep the stock dependency closure (including the gateway) without the split wheels.
    if separate_reader:
        package.extend(["--no-install-package", "ear-sequential-records"])
    if separate_activity:
        for name in ("ear-activity-notes", "ear-extraction"):
            package.extend(["--no-install-package", name])
    if recording_only and material_source:
        package.extend(["--package", "ear-device-exchange"])
    if sdk is not None:
        package = [
            "--package",
            "ear-device-exchange",
            "--extra",
            "worker",
            "--no-install-package",
            "earlink-pc",
        ]
    subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            *package,
            "--no-editable",
            "--no-dev",
            "--link-mode",
            "copy",
            "--python",
            str(python),
        ],
        cwd=REPO,
        env={
            **os.environ,
            "EAR_STOCK_WEB_SEPARATE_READER": "1" if separate_reader else "0",
            "EAR_STOCK_WEB_SEPARATE_ACTIVITY": "1" if separate_activity else "0",
            "UV_PROJECT_ENVIRONMENT": str(venv),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_COMPILE_BYTECODE": "0",
            "UV_HTTP_TIMEOUT": "180",
        },
        check=True,
    )
    if sdk is not None:
        import runpy

        spec = runpy.run_path(str(REPO / "deploy/fresh-host/build_device_image.py"))
        private = venv / "sdk"
        with sdk.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != spec["ARCHIVE_SHA256"]:
                raise ValueError("unexpected device SDK digest")
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:") as archive:
                archive.extractall(private, filter="data")
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                venv / "bin/python",
                "--no-deps",
                "--no-cache",
                private,
            ],
            check=True,
        )
    deps = venv / LIB
    if list(deps.glob("*.pth")) not in ([], [deps / "_virtualenv.pth"]):
        raise ValueError("unexpected startup hook or editable dependency in runtime")
    for link in deps.rglob("*"):
        if link.is_symlink() and not link.resolve(strict=True).is_relative_to(deps):
            raise ValueError("dependency escapes runtime")
    shutil.copytree(
        deps,
        target,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "_virtualenv.pth",
            "_virtualenv.py",
            "direct_url.json",
            "uv_cache.json",
            "uv_build.json",
        ),
    )


def split_applications(
    *, separate_reader, separate_activity, restricted, core_only, recording_only
):
    if separate_reader and (not restricted or core_only or recording_only):
        raise ValueError("--separate-reader requires --restricted stock")
    if separate_activity and (core_only or recording_only):
        raise ValueError("--separate-activity requires stock")
    apps = []
    if separate_activity:
        apps.append("activity_notes")
    if separate_reader:
        apps.append("sequential_records")
    return apps


def finish_split(release, apps, *, restricted):
    site = release / "python" / LIB
    # Install last: account, device and recording runtimes copy the host stdlib.
    for tree in (
        site,
        release / "rootfs/python" / LIB,
        release / "device-packages",
        release / "device-template/python" / LIB,
    ):
        for app in apps:
            modules = (app, "activity") if app == "activity_notes" else (app,)
            packages = (app, "extraction") if app == "activity_notes" else (app,)
            if any(any(tree.glob(f"ear_{pkg}*")) for pkg in packages) or any(
                any((tree / "ear_api").rglob(module)) for module in modules
            ):
                raise ValueError(f"unexpected bundled {app} in split release")
    if restricted:
        manager = site.parent / "ear_restricted_apps.py"
        shutil.copyfile(HERE / manager.name, manager)
        manager.chmod(0o444)


def build(
    python_archive,
    work,
    *,
    postgres_source=None,
    nats_archive=None,
    bwrap_source=None,
    device_sdk=None,
    core_only=False,
    recording_only=False,
    recording_runtime=None,
    restricted=False,
    separate_reader=False,
    separate_activity=False,
    instance=None,
):
    split = split_applications(
        separate_reader=separate_reader,
        separate_activity=separate_activity,
        restricted=restricted,
        core_only=core_only,
        recording_only=recording_only,
    )
    if instance is not None:
        from ear_instance import Instance

        if not restricted or not Instance.parse(instance).slot:
            raise ValueError("--instance NAME:SLOT requires --restricted")
    if recording_runtime == "npu":
        native_target(recording_runtime)
        if not restricted:
            raise ValueError("Ascend requires --restricted on ARM64")
    if restricted and (
        not bwrap_source or not postgres_source or not nats_archive or recording_runtime == "cuda"
    ):
        raise ValueError("restricted profile requires full CPU-capable distribution")
    release = work / "ear-portable"
    release.mkdir()
    unpack_python(python_archive, release)
    python = release / PYTHON
    site = release / "python" / LIB
    install_packages(
        python,
        work / "wheels-env",
        site,
        core_only=core_only,
        recording_only=recording_only,
        material_source=device_sdk is not None,
        separate_reader=separate_reader,
        separate_activity=separate_activity,
    )
    if split or ((core_only or recording_only) and not restricted):
        # Trust is anchored in the reviewed release, never a digest supplied by
        # the archive, the operator's data directory or the install command.
        subprocess.run(
            [
                python,
                "-IB",
                REPO / "tools/build_earmod.py",
                "--release-pins",
                release / "official-apps.json",
                *(arg for app in split for arg in ("--module", app)),
            ],
            cwd=work,
            env={"PATH": ""},
            check=True,
        )
    if recording_only:
        subprocess.run(
            [python, "-IB", REPO / "modules/core/stock_web/install.py", "recording_upload"],
            cwd=work,
            env={"PATH": ""},
            check=True,
        )
    if device_sdk is not None:
        if bwrap_source is None:
            raise ValueError("device exchange requires a complete isolated release")
        packages = release / "device-packages"
        install_packages(python, work / "device-env", packages, sdk=device_sdk)
        subprocess.run(
            [
                python,
                "-IBc",
                "import sys; from importlib.util import find_spec; "
                "assert not find_spec('earlink') and not find_spec('iroh'); "
                "sys.path.insert(0, sys.argv[1]); "
                "import ear_device_exchange.runtime, earlink, iroh",
                packages,
            ],
            cwd=work,
            env={"PATH": ""},
            check=True,
        )
    for name in (
        "ear",
        "supervisor.py",
        "site_config.py",
        "web_listener.py",
        "events.py",
        "lifecycle.py",
        "README.md",
    ):
        shutil.copyfile(HERE / name, release / name)
    (release / "ear").chmod(0o755)
    # No editable checkout, external interpreter, pip or executable search path in probe.
    subprocess.run(
        [
            python,
            "-IBc",
            "import sys,ssl,sqlite3,psycopg,ear_api,httpx,uvicorn;"
            "from pathlib import Path;from importlib.util import find_spec;"
            "from ear_api.portable_bootstrap import main;"
            "from ear_api.module_manifests import discover_internal_modules,"
            "discover_installed_modules;"
            "p=Path(ear_api.__file__).parent;assert p.is_relative_to(Path(sys.prefix));"
            "assert (p/'static/results-settings.js').is_file();"
            "internal=discover_internal_modules();assert internal;"
            "assert find_spec('ear_llm_gateway') is not None;"
            "installed=set(discover_installed_modules());"
            "assert bool(installed) == (sys.argv[1] != 'core');"
            "assert sys.argv[1] != 'recording' or installed == {'recording_upload'};"
            "assert (find_spec('ear_adapter') is not None) == (sys.argv[1] != 'core');"
            "bundled=lambda app: sys.argv[1]=='stock' and app not in sys.argv[2:];"
            "reader=bundled('sequential_records');activity=bundled('activity_notes');"
            "assert ('sequential_records' in installed) == reader;"
            "assert (find_spec('ear_sequential_records') is not None) == reader;"
            "assert ('activity_notes' in installed) == activity;"
            "assert ('activity' in internal) == activity;"
            "assert (find_spec('ear_activity_notes') is not None) == activity;"
            "assert (find_spec('ear_extraction') is not None) == activity;"
            "assert find_spec('pip') is None",
            "core" if core_only else "recording" if recording_only else "stock",
            *split,
        ],
        cwd=work,
        env={"PATH": "", "HOME": str(work)},
        check=True,
    )
    if postgres_source is not None:
        from build_postgres import build_postgres

        build_postgres(postgres_source, work, release)
        shutil.copyfile(HERE / "cluster.py", release / "cluster.py")
    if nats_archive is not None:
        from build_nats import install_nats

        install_nats(nats_archive, release)
    if bwrap_source is not None:
        from build_bwrap import build_bwrap, install_worker

        build_bwrap(bwrap_source, work, release)
        install_worker(REPO / "deploy", release)
    if restricted:
        from build_restricted import install_restricted

        install_restricted(HERE, release, devices=device_sdk is not None, instance=instance)
    if recording_runtime:
        if core_only or not bwrap_source or recording_runtime not in {"cpu", "cuda", "npu"}:
            raise ValueError("recording runtime requires a full recording-capable release")
        subprocess.run(
            [
                python,
                "-IB",
                REPO / "modules/preprocessing/recording/runtime/build_runtime.py",
                "--bundle",
                release,
                *(["--restricted"] if restricted else []),
                *(["--cuda"] if recording_runtime == "cuda" else []),
                *(["--npu"] if recording_runtime == "npu" else []),
            ],
            env={
                **os.environ,
                "PATH": f"{python.parent}:{os.environ['PATH']}",
                "UV_PYTHON": str(python),
            },
            check=True,
        )
        if not recording_only:
            subprocess.run(
                [python, "-IB", REPO / "deploy/portable/stock_grants.py", release], check=True
            )
    if split:
        finish_split(release, split, restricted=restricted)
    return release


def publish(
    python_archive,
    output,
    scratch,
    *,
    postgres_source=None,
    nats_archive=None,
    bwrap_source=None,
    source_revision=None,
    device_sdk=None,
    core_only=False,
    recording_only=False,
    recording_runtime=None,
    restricted=False,
    separate_reader=False,
    separate_activity=False,
    instance=None,
):
    machine = native_target(recording_runtime)
    if output.exists():
        raise FileExistsError("refusing to replace release")
    # Pack beside the destination, then no-replace link: a failed build is never published.
    with (
        tempfile.TemporaryDirectory(prefix="ear-build-", dir=scratch) as temp,
        tempfile.NamedTemporaryFile(prefix=".ear-", dir=output.parent) as artifact,
    ):
        release = build(
            python_archive,
            Path(temp).resolve(),
            postgres_source=postgres_source,
            nats_archive=nats_archive,
            bwrap_source=bwrap_source,
            device_sdk=device_sdk,
            core_only=core_only,
            recording_only=recording_only,
            recording_runtime=recording_runtime,
            restricted=restricted,
            separate_reader=separate_reader,
            separate_activity=separate_activity,
            instance=instance,
        )
        (release / "ARCHITECTURE").write_text(machine + "\n")
        if source_revision is not None:
            if len(source_revision) != 40 or any(
                c not in "0123456789abcdef" for c in source_revision
            ):
                raise ValueError("invalid Git commit identity")
            (release / "SOURCE_COMMIT").write_text(source_revision + "\n")
        with tarfile.open(fileobj=artifact, mode="w:gz", compresslevel=5) as tar:
            tar.add(release, arcname="ear-portable")
        artifact.flush()
        os.fsync(artifact.fileno())
        os.link(artifact.name, output)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--python-archive", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--scratch", type=Path, help="large temporary filesystem, not the release")
    p.add_argument("--postgres-source", type=Path, help="bundle the pinned PostgreSQL source build")
    p.add_argument("--nats-archive", type=Path, help="bundle the pinned NATS server and license")
    p.add_argument("--bwrap-source", type=Path, help="build the pinned unprivileged worker helper")
    p.add_argument("--source-revision", help="commit exported by release.py")
    devices = p.add_mutually_exclusive_group(required=True)
    devices.add_argument(
        "--device-sdk", type=Path, help="private pinned SDK archive from release.py"
    )
    devices.add_argument("--without-earlink", action="store_true", help="public build without SDK")
    profiles = p.add_mutually_exclusive_group()
    profiles.add_argument(
        "--recording-only",
        action="store_true",
        help="include only the recording application and runtime",
    )
    profiles.add_argument(
        "--core-only", action="store_true", help="omit stock business packages and views"
    )
    profiles.add_argument(
        "--separate-reader",
        action="store_true",
        help="deliver the reader separately from restricted stock releases",
    )
    p.add_argument(
        "--separate-activity",
        action="store_true",
        help="deliver Activities & Notes and its extraction worker separately from stock releases",
    )
    p.add_argument("--restricted", action="store_true")
    p.add_argument("--instance")
    p.add_argument("--recording-runtime", choices=("cpu", "cuda", "npu"))
    args = p.parse_args()
    publish(
        args.python_archive,
        args.output,
        args.scratch,
        postgres_source=args.postgres_source,
        nats_archive=args.nats_archive,
        bwrap_source=args.bwrap_source,
        source_revision=args.source_revision,
        device_sdk=args.device_sdk,
        core_only=args.core_only,
        recording_only=args.recording_only,
        recording_runtime=args.recording_runtime,
        restricted=args.restricted,
        separate_reader=args.separate_reader,
        separate_activity=args.separate_activity,
        instance=args.instance,
    )


if __name__ == "__main__":
    main()
