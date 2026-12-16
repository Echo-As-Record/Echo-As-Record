"""Relocate sealed synthetic recording assets without models, root, or a live broker."""

import ctypes
import hashlib
import json
import platform
import runpy
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from modules.preprocessing.recording.runtime import build_runtime as builder

RUNTIME = Path("runtimes/recording_upload")
COMPILER = pytest.mark.skipif(
    sys.platform != "linux"
    or platform.machine() not in {"x86_64", "aarch64"}
    or not shutil.which("gcc"),
    reason="requires the Linux release toolchain",
)


def _relocate(tmp_path, *, restricted):
    bundle, target = tmp_path / "bundle", tmp_path / "stage"
    root = bundle / RUNTIME
    builder.seal(bundle, root, cuda=False, restricted=restricted)
    grants = (bundle / "module-grants.json").read_bytes()
    digest = json.loads(grants)["modules"]["recording_upload"]["options"]["sha256"]
    (target / "site").mkdir(parents=True)
    (target / "web").mkdir()
    builder.detach(bundle, target, restricted=restricted)
    assert not root.exists() and not (bundle / "recording-jail").exists()
    assert (bundle / "module-grants.json").read_bytes() == grants
    assert (target / "site").is_dir() and (target / "web").is_dir()
    assert hashlib.sha256((target / RUNTIME / "inventory.json").read_bytes()).hexdigest() == digest
    return target.rename(tmp_path / "installed slot")


@COMPILER
def test_detached_native_launchers(tmp_path):
    if ctypes.CDLL(None).syscall(444, 0, 0, 1) < 3:
        pytest.skip("requires Landlock ABI 3")
    root = tmp_path / "bundle" / RUNTIME
    (root / "bin").mkdir(parents=True)
    subprocess.run(
        ["gcc", "-static", "-xc", "-", "-o", root / "bin/ffmpeg"],
        input=b"int main(void){return 0;}",
        check=True,
    )
    shutil.copy2(root / "bin/ffmpeg", root / "bin/ffprobe")
    builder.interpreter(root)
    (root / "recognize.py").write_text(
        "import sys; assert sys.flags.isolated and sys.flags.no_site; print('detached')"
    )
    slot = _relocate(tmp_path, restricted=False)
    assert not (slot / "python").exists()
    tools = slot / RUNTIME / "isolated"
    scratch = tmp_path / "private"
    scratch.mkdir(mode=0o700)
    for name in ("ffmpeg", "ffprobe"):
        subprocess.run([tools / name, "-version"], cwd=scratch, env={}, check=True)
    assert (
        subprocess.check_output(
            [tools / "recognize", "--check", "cpu-cpu-cpu"], cwd=scratch, env={}
        )
        == b"detached\n"
    )


@COMPILER
def test_detached_restricted_relays(tmp_path, monkeypatch):
    bundle = tmp_path / "bundle"
    (bundle / "runtimes").mkdir(parents=True)
    builder.interpreter(bundle)
    lib = Path("python/lib/python3.12")
    (bundle / lib / "site-packages").mkdir()
    (bundle / lib / "ear_restricted_apps.py").write_text("raise AssertionError")
    (bundle / lib / "ear-instance.txt").write_text("fixture:1\n")
    # The real relay calls installed() before connecting. Stop at that boundary:
    # no test contacts an instance socket or needs a root-owned descriptor.
    (bundle / lib / "ear_instance.py").write_text(
        """import sys
from pathlib import Path
class Instance:
    @classmethod
    def parse(cls, spec):
        assert spec == 'fixture:1'
        cls.tasks = range(700000, 800000)
        return cls()
def installed():
    assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    assert Path(sys.executable).resolve().parents[2] == Path(sys.argv[0]).resolve().parents[2]
    print(sys.argv[1], Path(__file__).with_name('ear-instance.txt').read_text().strip())
    raise SystemExit(0)
"""
    )
    instance = ModuleType("ear_instance")
    instance.__dict__.update(runpy.run_path(str(bundle / lib / "ear_instance.py")))
    monkeypatch.setitem(sys.modules, "ear_instance", instance)
    monkeypatch.setattr(builder, "jail_libraries", lambda bundle, jail: None)
    monkeypatch.setattr(builder, "restricted_cpu_support", lambda jail: None)
    jail = bundle / "recording-jail"
    jail.mkdir()
    (jail / "recognize.py").write_text("# synthetic")
    slot = _relocate(tmp_path, restricted=True)
    assert not (slot / lib / "site-packages").exists()
    assert not (slot / lib / "ear_restricted_apps.py").exists()
    work = slot / "recording-jail/work"
    assert stat.S_IMODE(work.stat().st_mode) == 0o711 and not any(work.iterdir())
    for tree, manifest in ((RUNTIME, "inventory.json"), (Path("recording-jail"), "jail.json")):
        for name, digest in json.loads((slot / RUNTIME / manifest).read_bytes()).items():
            assert hashlib.sha256((slot / tree / name).read_bytes()).hexdigest() == digest
    for name in ("recognize", "ffmpeg", "ffprobe"):
        output = subprocess.check_output([slot / RUNTIME / "isolated" / name], env={}, cwd="/")
        assert output == f"{name} fixture:1\n".encode()


def test_refuse_unsafe_detach_before_moving(tmp_path):
    bundle, target = tmp_path / "bundle", tmp_path / "stage"
    root = bundle / RUNTIME
    root.mkdir(parents=True)
    (root / "inventory.json").write_text("{}")
    (root / "jail.json").write_text("{}")
    work = bundle / "recording-jail/work"
    work.mkdir(parents=True)
    target.mkdir()
    with pytest.raises(ValueError, match="inconsistent"):
        builder.detach(bundle, target, restricted=False)
    with pytest.raises(ValueError, match="overlapping"):
        builder.detach(bundle, work, restricted=True)
    work.chmod(0o755)
    with pytest.raises(ValueError, match="work directory"):
        builder.detach(bundle, target, restricted=True)
    work.chmod(0o711)
    (work / "stale").mkdir()
    with pytest.raises(ValueError, match="work directory"):
        builder.detach(bundle, target, restricted=True)
    (target / "runtimes").symlink_to(bundle / "runtimes")
    with pytest.raises(ValueError, match="replace"):
        builder.detach(bundle, target, restricted=True)
    assert root.is_dir() and (work / "stale").is_dir()
