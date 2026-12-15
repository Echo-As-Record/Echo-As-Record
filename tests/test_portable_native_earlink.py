"""Private SDK selection must never silently fall back or leak into a public build."""

import hashlib
import platform
import runpy
import subprocess
import tarfile
from pathlib import Path

import pytest

from deploy.portable.native import build, build_bwrap, release


def test_native_requires_authorized_source_or_explicit_opt_out(monkeypatch, tmp_path):
    monkeypatch.delenv("EARLINK_CHECKOUT", raising=False)
    with pytest.raises(ValueError, match="--without-earlink"):
        release.device_checkout(None, False)
    monkeypatch.setenv("EARLINK_CHECKOUT", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="directory"):
        release.device_checkout(None, False)
    assert release.device_checkout(tmp_path, False) == tmp_path
    assert release.device_checkout(None, True) is None
    with pytest.raises(ValueError, match="conflicts"):
        release.device_checkout(tmp_path, True)


def test_private_default_rejects_remote_docker_before_export(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(build.__file__).parent))
    monkeypatch.setenv("EARLINK_CHECKOUT", str(tmp_path))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "tcp://example.invalid:2376")
    with pytest.raises(ValueError, match="local Unix Docker"):
        release.release("HEAD", tmp_path, tmp_path, tmp_path, tmp_path / "out", tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("public", [False, True])
def test_named_release_passes_only_reviewed_archive_or_explicit_exclusion(
    monkeypatch, tmp_path, public
):
    import sys

    monkeypatch.syspath_prepend(str(Path(build.__file__).parent))
    monkeypatch.setitem(sys.modules, "build", build)
    monkeypatch.setitem(sys.modules, "build_bwrap", build_bwrap)
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    checkout = tmp_path / "authorized"
    checkout.mkdir()
    monkeypatch.setenv("EARLINK_CHECKOUT", str(checkout))
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    python = tmp_path / "python.tar.gz"
    with tarfile.open(python, "w:gz"):
        pass
    monkeypatch.setitem(build.PBS, "aarch64", hashlib.sha256(python.read_bytes()).hexdigest())
    monkeypatch.setattr(build_bwrap, "verify_source", lambda path: None)
    commit = "a" * 40
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: commit)

    def export(source, dest):
        assert not public and source == checkout
        dest.write_bytes(b"synthetic")
        return "pin"

    monkeypatch.setattr(
        runpy, "run_path", lambda path: {"sdk_archive": export, "ARCHIVE_SHA256": "pin"}
    )

    def run(args, **kwargs):
        if args[:2] == ["git", "archive"]:
            with tarfile.open(
                args[3].removeprefix("--output="), "w", pax_headers={"comment": commit}
            ) as archive:
                archive.addfile(tarfile.TarInfo("snapshot"))
        elif args[:2] == ["docker", "build"]:
            args[args.index("--iidfile") + 1].write_text("builder")
        else:
            assert args[:2] == ["docker", "run"]
            assert str(checkout) not in " ".join(map(str, args))
            assert args[args.index("--instance") + 1] == "next:1"
            assert args[args.index("--recording-runtime") + 1] == "npu"
            assert ("--without-earlink" in args) == public
            mounts = [a for a in args if "dst=/inputs/sdk.tar" in str(a)]
            if public:
                assert not mounts and "--device-sdk" not in args
            else:
                assert len(mounts) == 1 and mounts[0].endswith(",readonly")
                assert args[args.index("--device-sdk") + 1] == "/inputs/sdk.tar"
            work = next(tmp_path.glob("ear-release-*"))
            (work / "build/native.tar.gz").write_bytes(b"candidate")

    monkeypatch.setattr(subprocess, "run", run)
    output = tmp_path / "out"
    release.release(
        commit,
        python,
        python,
        python,
        output,
        tmp_path,
        bwrap_source=python,
        restricted=True,
        instance="next:1",
        recording_runtime="npu",
        without_earlink=public,
    )
    assert output.read_bytes() == b"candidate"
