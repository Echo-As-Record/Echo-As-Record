"""Build the native candidate from *only* a specific Git commit, on the baseline toolchain."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def device_checkout(checkout: Path | None, without_earlink: bool) -> Path | None:
    if without_earlink:
        if checkout is not None:
            raise ValueError("--without-earlink conflicts with --earlink-checkout")
        return None
    if checkout is None:
        source = os.environ.get("EARLINK_CHECKOUT")
        if not source:
            raise ValueError(
                "EarLink is included by default: supply --earlink-checkout or EARLINK_CHECKOUT "
                "(authorized Git clone), or explicitly select --without-earlink for a public build"
            )
        checkout = Path(source)
    if not checkout.is_dir():
        raise ValueError("EarLink requires an authorized local Git checkout directory")
    return checkout


def release(
    revision: str,
    python: Path,
    postgres: Path,
    nats: Path,
    output: Path,
    scratch: Path,
    *,
    bwrap_source: Path | None = None,
    earlink_checkout: Path | None = None,
    without_earlink: bool = False,
    restricted: bool = False,
    separate_reader: bool = False,
    separate_activity: bool = False,
    separate_recording: bool = False,
    instance: str | None = None,
    core_only: bool = False,
    recording_only: bool = False,
    recording_runtime: str | None = None,
) -> None:
    from build import PBS, native_target, split_applications

    split_applications(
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
    machine = native_target(recording_runtime)
    target = "linux/arm64" if machine == "aarch64" else "linux/amd64"
    if recording_runtime == "npu" and not restricted:
        raise ValueError("Ascend requires --restricted")
    if restricted and recording_runtime == "cuda":
        raise ValueError("restricted releases do not support CUDA")
    if separate_recording and (core_only or recording_only):
        raise ValueError("--separate-recording requires stock")
    companion = output.with_name(output.name + ".recording.earpack")
    if os.path.lexists(output) or (separate_recording and os.path.lexists(companion)):
        raise FileExistsError("refusing to overwrite release")
    earlink_checkout = device_checkout(earlink_checkout, without_earlink)
    if earlink_checkout is not None:
        # Never hand a private SDK mount to a remote Docker context.
        endpoint = os.environ.get("DOCKER_HOST")
        if os.environ.get("DOCKER_CONTEXT") or not endpoint:
            endpoint = subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                text=True,
            ).strip()
        if not endpoint.startswith("unix:///"):
            raise ValueError("private device builds require a local Unix Docker endpoint")
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"],
        cwd=ROOT,
        text=True,
    ).strip()
    with tempfile.TemporaryDirectory(prefix="ear-release-", dir=scratch) as name:
        work = Path(name).resolve()
        src = work / "source"
        src.mkdir()
        archive = work / "snapshot.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive}", commit], cwd=ROOT, check=True
        )
        with tarfile.open(archive) as tar:
            if tar.pax_headers.get("comment") != commit:
                raise ValueError("exported Git archive revision mismatch")
            tar.extractall(src, filter="data")
        sdk = work / "sdk.tar"
        if earlink_checkout is not None:
            import runpy

            spec = runpy.run_path(str(src / "deploy/fresh-host/build_device_image.py"))
            if spec["sdk_archive"](earlink_checkout, sdk) != spec["ARCHIVE_SHA256"]:
                raise ValueError("wrong device SDK export")
        from build_bwrap import NAME, URL, verify_source

        if bwrap_source is None:
            bwrap_source = work / NAME
            subprocess.run(
                [
                    "curl",
                    "--fail",
                    "--location",
                    "--proto",
                    "=https",
                    "--retry",
                    "2",
                    "--max-time",
                    "120",
                    "--output",
                    bwrap_source,
                    URL,
                ],
                check=True,
            )
        verify_source(bwrap_source)
        with python.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != PBS[machine]:
                raise ValueError("wrong Python bootstrap archive")
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:gz") as tar:
                tar.extractall(work / "bootstrap", filter="data")
        iid = work / "builder.id"
        empty = work / "context"
        empty.mkdir()
        subprocess.run(
            [
                "docker",
                "build",
                "--platform",
                target,
                "--iidfile",
                iid,
                "-f",
                src / "deploy/portable/native/Dockerfile.builder",
                empty,
            ],
            check=True,
        )
        build = work / "build"
        build.mkdir()
        (build / "home").mkdir()
        args = [
            "docker",
            "run",
            "--platform",
            target,
            "--rm",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "-e",
            "HOME=/work/home",
        ]
        for host, guest, writable in (
            (src, "/src", True),
            (work / "bootstrap/python", "/interpreter", False),
            (python.resolve(strict=True), "/inputs/python.tar.gz", False),
            (postgres.resolve(strict=True), "/inputs/postgresql.tar.bz2", False),
            (nats.resolve(strict=True), "/inputs/nats.tar.gz", False),
            (bwrap_source.resolve(strict=True), "/inputs/bwrap.tar.xz", False),
            (build, "/work", True),
        ):
            if "," in str(host):
                raise ValueError("unsupported comma in Docker bind source")
            args.extend(
                ["--mount", f"type=bind,src={host},dst={guest}" + ("" if writable else ",readonly")]
            )
        extra = ["--core-only"] if core_only else []
        if restricted:
            extra.append("--restricted")
            if instance is not None:
                extra.extend(["--instance", instance])
        if recording_runtime:
            extra.extend(["--recording-runtime", recording_runtime])
        if separate_reader:
            extra.append("--separate-reader")
        if separate_recording:
            extra.append("--separate-recording")
        if separate_activity:
            extra.append("--separate-activity")
        if recording_only:
            extra.append("--recording-only")
        if without_earlink:
            extra.append("--without-earlink")
        else:
            args.extend(["--mount", f"type=bind,src={sdk},dst=/inputs/sdk.tar,readonly"])
            extra.extend(["--device-sdk", "/inputs/sdk.tar"])
        subprocess.run(
            [
                *args,
                iid.read_text().strip(),
                *extra,
                "--python-archive",
                "/inputs/python.tar.gz",
                "--postgres-source",
                "/inputs/postgresql.tar.bz2",
                "--nats-archive",
                "/inputs/nats.tar.gz",
                "--bwrap-source",
                "/inputs/bwrap.tar.xz",
                "--source-revision",
                commit,
                "--scratch",
                "/work",
                "--output",
                "/work/native.tar.gz",
            ],
            check=True,
        )
        artifacts = [(build / "native.tar.gz", output)]
        if separate_recording:
            artifacts.insert(0, (build / "native.tar.gz.recording.earpack", companion))
        for source, destination in artifacts:
            with (
                tempfile.NamedTemporaryFile(dir=output.parent, prefix=".ear-release-") as staged,
                source.open("rb") as built,
            ):
                shutil.copyfileobj(built, staged)
                staged.flush()
                os.fsync(staged.fileno())
                os.link(staged.name, destination)
    print(f"Built Git commit {commit}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--revision", required=True)
    for flag in ("python-archive", "postgres-source", "nats-archive", "output", "scratch"):
        p.add_argument("--" + flag, type=Path, required=True)
    p.add_argument(
        "--bwrap-source", type=Path, help="verified archive (default: download on the build host)"
    )
    devices = p.add_mutually_exclusive_group()
    devices.add_argument(
        "--earlink-checkout",
        type=Path,
        help="authorized Git checkout for the default device worker (env: EARLINK_CHECKOUT)",
    )
    devices.add_argument(
        "--without-earlink",
        action="store_true",
        help="build a public archive without the private SDK",
    )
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
    p.add_argument(
        "--restricted", action="store_true", help="dedicated single-container UID profile"
    )
    p.add_argument("--instance", help="restricted release identity NAME:SLOT (example next:1)")
    p.add_argument("--separate-recording", action="store_true")
    p.add_argument("--recording-runtime", choices=("cpu", "cuda", "npu"))
    args = p.parse_args()
    release(
        args.revision,
        args.python_archive,
        args.postgres_source,
        args.nats_archive,
        args.output,
        args.scratch,
        bwrap_source=args.bwrap_source,
        earlink_checkout=args.earlink_checkout,
        without_earlink=args.without_earlink,
        core_only=args.core_only,
        restricted=args.restricted,
        separate_reader=args.separate_reader,
        separate_activity=args.separate_activity,
        separate_recording=args.separate_recording,
        instance=args.instance,
        recording_only=args.recording_only,
        recording_runtime=args.recording_runtime,
    )
