"""Supervisor/packager invariants; these are not release-archive acceptance."""

import runpy
import socket
import stat
from pathlib import Path

import pytest

NATIVE = Path(__file__).resolve().parents[1] / "deploy/portable/native"
SUPERVISOR = runpy.run_path(str(NATIVE / "supervisor.py"))
BUILD = runpy.run_path(str(NATIVE / "build.py"))


def test_xdg_defaults_are_private_and_lookup_does_not_create(tmp_path):
    layout = SUPERVISOR["layout"]
    env = {"HOME": str(tmp_path / "home")}
    with pytest.raises(FileNotFoundError):
        layout(env, create=False)
    data, config, handoff = layout(env, create=True)
    assert data == Path(env["HOME"]) / ".local/share/ear-portable/data"
    assert config == Path(env["HOME"]) / ".config/ear-portable/config"
    assert handoff == Path(env["HOME"]) / ".local/state/ear-portable/handoff"
    for root in (data, config, handoff):
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
    data.chmod(0o755)
    with pytest.raises(ValueError, match="private"):
        layout(env, create=True)
    assert stat.S_IMODE(data.stat().st_mode) == 0o755  # don't repair a possibly foreign tree


def test_reject_aliased_or_untrusted_xdg_before_writing(tmp_path):
    base = tmp_path / "xdg"
    base.symlink_to(tmp_path, target_is_directory=True)
    env = {"HOME": str(tmp_path), "XDG_DATA_HOME": str(base)}
    with pytest.raises(ValueError, match="untrusted"):
        SUPERVISOR["layout"](env, create=True)
    assert not (tmp_path / "ear-portable").exists()
    with pytest.raises(ValueError, match="absolute"):
        SUPERVISOR["layout"](env | {"XDG_DATA_HOME": "relative"}, create=True)


def test_control_socket_is_kernel_scoped_to_real_data_not_a_pid_file(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    address = runpy.run_path(str(NATIVE / "lifecycle.py"))["control_address"]
    assert address(first) != address(second)
    with (
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as original,
        socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as duplicate,
    ):
        original.bind(address(first))
        with pytest.raises(OSError):
            duplicate.bind(address(first))
        duplicate.bind(address(second))
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as restart:
        restart.bind(address(first))


def test_builder_refuses_substituted_interpreter_before_unpacking(tmp_path):
    archive = tmp_path / "not-the-release.tar.gz"
    archive.write_bytes(b"not a standalone interpreter")
    with pytest.raises(ValueError, match="wrong standalone Python"):
        BUILD["unpack_python"](archive, tmp_path / "dest")
    assert not (tmp_path / "dest").exists()
