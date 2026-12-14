"""Release inputs are pinned per native ABI, never inferred from user filenames."""

from __future__ import annotations

import hashlib
import io
import platform
import tarfile
from unittest.mock import patch

import pytest

from deploy.portable.native import build, build_nats


@pytest.mark.parametrize(("machine", "suffix"), [("aarch64", "arm64"), ("x86_64", "amd64")])
def test_native_archives(monkeypatch, tmp_path, machine, suffix):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: machine)
    assert build.native_target("cpu") == machine
    assert build_nats.ARTIFACTS[machine][0] == suffix
    assert build.PBS["x86_64"] != build.PBS["aarch64"]
    assert build_nats.ARTIFACTS["x86_64"][1] != build_nats.ARTIFACTS["aarch64"][1]
    archive = tmp_path / "synthetic.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in ("LICENSE", "nats-server"):
            member = tarfile.TarInfo(f"nats-server-v{build_nats.VERSION}-linux-{suffix}/{name}")
            member.size = len(name)
            tar.addfile(member, io.BytesIO(name.encode()))
    with pytest.raises(ValueError, match="wrong NATS"):
        build_nats.install_nats(archive, tmp_path)
    with pytest.raises(ValueError, match="wrong standalone Python"):
        build.unpack_python(archive, tmp_path)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    monkeypatch.setitem(build_nats.ARTIFACTS, machine, (suffix, digest))
    with patch.object(
        build_nats.subprocess, "check_output", return_value=f"nats-server: v{build_nats.VERSION}"
    ):
        build_nats.install_nats(archive, tmp_path)
    assert (tmp_path / "nats/nats-server").read_bytes() == b"nats-server"


def test_reject_unsupported_build_before_creating_artifacts(monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    with pytest.raises(ValueError, match="CPU runtime"):
        build.publish(None, tmp_path / "out", tmp_path, recording_runtime="cuda")
    assert build.native_target("npu") == "aarch64"
    with pytest.raises(ValueError, match="--restricted"):
        build.build(None, tmp_path, recording_runtime="npu")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    with pytest.raises(ValueError, match="Ascend requires native ARM64"):
        build.publish(None, tmp_path / "out", tmp_path, recording_runtime="npu", restricted=True)
    monkeypatch.setattr(platform, "machine", lambda: "armv7l")
    with pytest.raises(ValueError, match="native Linux"):
        build.publish(None, tmp_path / "out", tmp_path)
    assert not list(tmp_path.iterdir())
