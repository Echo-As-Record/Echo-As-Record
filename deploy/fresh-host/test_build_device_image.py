"""The only maintainer-provided BuildKit input is a normalized, pinned package archive."""

import hashlib
import importlib.util
import io
import subprocess
import tarfile
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "build_device_image", Path(__file__).with_name("build_device_image.py")
)
assert spec and spec.loader
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)


def test_tracked_sdk_only_deterministic_and_fail_closed(tmp_path, monkeypatch):
    clone = tmp_path / "sdk"
    clone.mkdir()

    def git(*argv):
        return subprocess.check_output(["git", "-C", str(clone), *argv], text=True).strip()

    git("init", "-q")
    project = clone / "examples/pc"
    project.mkdir(parents=True)
    src = project / "synthetic.py"
    src.write_bytes(b"fixture = True\n")
    (clone / "private-other.txt").write_text("synthetic unrelated file")
    git("add", ".")
    git(
        "-c",
        "user.email=dev@example.invalid",
        "-c",
        "user.name=Fixture",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "fixture",
    )
    monkeypatch.setattr(b, "PIN", git("rev-parse", "HEAD"))
    monkeypatch.setattr(b, "TREE", git("rev-parse", "HEAD:examples/pc"))
    src.write_bytes(b"uncommitted")
    (project / "untracked.key").write_text("not real; must not be included")
    archives = [tmp_path / "a.tar", tmp_path / "b.tar"]
    digests = [b.sdk_archive(clone, p) for p in archives]
    assert digests == [hashlib.sha256(archives[0].read_bytes()).hexdigest()] * 2
    with tarfile.open(fileobj=io.BytesIO(archives[1].read_bytes())) as f:
        assert f.getnames() == ["synthetic.py"]
        file = f.extractfile("synthetic.py")
        assert file is not None and file.read() == b"fixture = True\n"
    monkeypatch.setattr(b, "TREE", "a" * 40)
    with pytest.raises(ValueError, match="reviewed pin"):
        b.sdk_archive(clone, tmp_path / "rejected.tar")
    assert not (tmp_path / "rejected.tar").exists()


def test_sdk_and_builder_pins_agree_with_image_recipe():
    repo = Path(__file__).resolve().parents[2]
    assert b.PIN in (repo / "modules/core/device_exchange/pyproject.toml").read_text()
    assert b.ARCHIVE_SHA256 in (repo / "deploy/Dockerfile.device-exchange").read_text()
