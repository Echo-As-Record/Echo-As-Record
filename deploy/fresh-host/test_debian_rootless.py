"""Synthetic prerequisites, package bytes, systemd and Docker responses. No daemons."""

import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import debian_rootless as m


@pytest.mark.parametrize(
    "text,ok",
    [
        ("dedicated:100000:65536", True),
        ("1000:100000:65536\nother:165536:65536", True),
        ("other:100000:65536", False),
        ("dedicated:110000:65536", False),
        ("dedicated:100000:65537", False),
        ("dedicated:100000:65536\nother:99999:2", False),
        ("1000:100000:65536\ndedicated:100000:65536", False),
        ("dedicated:100000:65536\ndedicated:200000:65536", False),
        ("bad", False),
    ],
)
def test_subid_exclusive_exact(text, ok):
    if ok:
        m.subids(text, "dedicated")
    else:
        with pytest.raises(m.Blocked):
            m.subids(text, "dedicated")


def test_no_package_scripts_or_links_in_staging(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    src = tmp_path / "unpacked"
    binary = src / "usr/bin"
    binary.mkdir(parents=True)
    for name in m.ENGINE:
        (binary / name).write_bytes(b"not an executable")
    (src / "postinst").write_bytes(b"never execute")
    destination = tmp_path / "bin"
    digest = m.stage_engine(src, destination)
    assert set(os.listdir(destination)) == m.ENGINE and m.engine_digest(destination) == digest
    with pytest.raises(FileExistsError):
        m.stage_engine(src, destination)
    alternate = src / "usr/sbin"
    alternate.mkdir()
    (alternate / "dockerd").symlink_to("/bin/sh")
    with pytest.raises(m.Blocked, match="ambiguous"):
        m.stage_engine(src, tmp_path / "bad")


def test_engine_identity_checks_every_payload(tmp_path):
    for name in m.ENGINE:
        f = tmp_path / name
        f.write_bytes(b"synthetic")
        f.chmod(0o755)
    before = m.engine_digest(tmp_path)
    (tmp_path / "runc").write_bytes(b"drift")
    assert m.engine_digest(tmp_path) != before
    (tmp_path / "extra").touch()
    with pytest.raises(m.Blocked):
        m.engine_digest(tmp_path)


def test_refuses_unapproved_engine_before_execution(tmp_path, monkeypatch):
    for name in m.ENGINE:
        (tmp_path / name).touch()
        (tmp_path / name).chmod(0o755)
    monkeypatch.setattr(m, "BIN", tmp_path)
    monkeypatch.setattr(m, "safe", lambda *a: None)
    monkeypatch.setattr(m, "call", lambda *a: pytest.fail("unapproved engine must not execute"))
    with pytest.raises(m.Blocked, match="digest mismatch"):
        m.check_engine("0" * 64)


def test_unit_is_one_new_user_daemon_and_no_tcp():
    unit = m.unit()
    assert "Delegate=yes" in unit and "/usr/bin/env -i " in unit
    assert "--data-root=%h/.local/share/ear-rootless/data" in unit
    assert "--host=unix://%t/docker.sock" in unit and unit.count("--host=") == 1
    assert "tcp://" not in unit and "/var/run/docker" not in unit and "sudo" not in unit


def test_collision_stops_before_any_write(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "check_engine", lambda *_: "fixed-checksums")
    monkeypatch.setattr(m.os.path, "lexists", lambda p: p == Path("/run/docker.sock"))
    monkeypatch.setattr(m, "call", lambda *a: pytest.fail("must stop on collision"))
    with pytest.raises(m.Blocked, match="pre-existing"):
        m.bootstrap(tmp_path, "expected", socket.gethostname())
    assert not any(tmp_path.iterdir())


def test_system_unit_even_if_stopped_is_a_conflict(tmp_path, monkeypatch):
    monkeypatch.setattr(m.os.path, "lexists", lambda path: False)
    monkeypatch.setattr(
        m, "call", lambda *argv: "loaded" if "containerd.service" in argv else "not-found"
    )
    with pytest.raises(m.Blocked, match="system daemon"):
        m.unused(tmp_path)


def test_unsupported_distro_before_any_subprocess(monkeypatch):
    monkeypatch.setattr(
        m.platform, "freedesktop_os_release", lambda: {"ID": "not-debian", "VERSION_ID": "13"}
    )
    monkeypatch.setattr(m, "call", lambda *argv: pytest.fail("no commands on unsupported distro"))
    with pytest.raises(m.Blocked, match="only Debian"):
        m.require_base()


def test_new_user_service_activation_is_exact(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "RUNTIME", tmp_path)
    monkeypatch.setattr(m, "check_engine", lambda *_: "fixed-checksums")
    monkeypatch.setattr(m, "unused", lambda *_: None)
    monkeypatch.setattr(m, "private_dirs", lambda p, h: p.mkdir(parents=True))
    state, unit = m.layout(tmp_path)
    calls = []

    def run(*argv):
        calls.append(argv)
        if argv[2] == "show":
            return {"FragmentPath": str(unit), "DropInPaths": "", "ActiveState": "inactive"}[
                argv[-2].split("=")[1]
            ]
        if "enable" in argv:
            (tmp_path / "docker.sock").touch()
        return ""

    monkeypatch.setattr(m, "call", run)
    monkeypatch.setattr(m, "doctor", lambda h, pin: calls.append(("doctor", pin)))
    m.bootstrap(tmp_path, "approved", socket.gethostname())
    assert unit.read_text() == m.unit() and (state / "config.json").read_text() == "{}\n"
    assert calls[-2:] == [
        ("/usr/bin/systemctl", "--user", "enable", "--now", m.UNIT),
        ("doctor", "approved"),
    ]
    assert all(c[:2] == ("/usr/bin/systemctl", "--user") for c in calls[:-1])


def test_wrong_host_before_tools_or_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "check_engine", lambda *_: pytest.fail("wrong host"))
    with pytest.raises(m.Blocked, match="confirm-host"):
        m.bootstrap(tmp_path, "0" * 64, "wrong host")
    assert not any(tmp_path.iterdir())


def test_no_enable_if_systemd_redirects_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "check_engine", lambda *_: "fixed-checksums")
    monkeypatch.setattr(m, "unused", lambda *_: None)
    monkeypatch.setattr(m, "private_dirs", lambda p, h: p.mkdir(parents=True))
    commands = []

    def run(*argv):
        commands.append(argv)
        return "/foreign/unit"

    monkeypatch.setattr(m, "call", run)
    with pytest.raises(m.Blocked, match="unexpected unit"):
        m.bootstrap(tmp_path, "0" * 64, socket.gethostname())
    assert not any("enable" in c or "start" in c for c in commands)


def test_prerequisites_never_sudo_or_use_ambient_docker(monkeypatch):
    calls = []
    monkeypatch.setattr(
        m.pwd, "getpwuid", lambda n: SimpleNamespace(pw_dir="/home/host", pw_name="host")
    )

    def command(a, **kw):
        calls.append((a, kw))
        return SimpleNamespace(returncode=4, stdout="not-found\n")

    monkeypatch.setattr(m.subprocess, "run", command)
    assert (
        m.call("/usr/bin/systemctl", "--user", "show", "missing", "--property=LoadState", "--value")
        == "not-found"
    )
    with pytest.raises(m.Blocked):
        m.call("/usr/bin/other")
    assert all(
        "DOCKER_HOST" not in kw["env"] and kw["cwd"] == "/" and not kw.get("shell")
        for _, kw in calls
    )


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "identity",
        "rootful",
        "cgroups",
        "driver",
        "root",
        "limit",
        "version",
        "topology",
        "dropin",
        "reboot-drift",
    ],
)
def test_doctor_queries_only_private_endpoint(tmp_path, monkeypatch, bad):
    # Synthetic endpoint metadata, works on CI without UID 1000 ownership.
    state, service = m.layout(tmp_path)
    service.parent.mkdir(parents=True)
    service.write_text(m.unit())
    state.mkdir(parents=True)
    (state / "config.json").write_text("{}\n")
    monkeypatch.setattr(m, "RUNTIME", tmp_path)
    (state / "engine.sha256").write_text("wrong" if bad == "reboot-drift" else "fixed-checksums")
    monkeypatch.setattr(m, "check_engine", lambda h: "fixed-checksums")
    monkeypatch.setattr(m, "safe", lambda *a, **k: None)
    real = Path.lstat

    def info(self):
        if self == tmp_path / "docker.sock":
            return SimpleNamespace(
                st_mode=0o140660,
                st_nlink=1,
                st_uid=1000,
                st_gid=1000,
                st_dev=2,
                st_ino=3,
                st_ctime_ns=123,
            )
        return real(self)

    monkeypatch.setattr(Path, "lstat", info)
    calls = []

    def run(*a):
        calls.append(a)
        if a[0] == "/usr/bin/systemctl":
            return {
                "LoadState": "loaded",
                "ActiveState": "active",
                "FragmentPath": str(service),
                "DropInPaths": "rogue" if bad == "dropin" else "",
                "UnitFileState": "enabled",
            }[a[-2].split("=")[1]]
        assert a[1:5] == (
            "--config",
            "/proc/self/fd",
            "--host",
            "unix://" + str(tmp_path / "docker.sock"),
        )
        if a[5] == "info":
            return "\n".join(
                map(
                    json.dumps,
                    [
                        socket.gethostname() if bad != "identity" else "wrong",
                        ["name=rootless"] if bad != "rootful" else [],
                        "systemd" if bad != "driver" else "cgroupfs",
                        "2" if bad != "cgroups" else "1",
                        str(state / "data") if bad != "root" else "/var/lib/docker",
                        True,
                        bad != "limit",
                    ],
                )
            )
        if a[5] == "version":
            return "1.45" if bad == "version" else "1.48"
        assert a[5:7] == ("network", "inspect")
        return "null" if bad == "topology" else "true"

    monkeypatch.setattr(m, "call", run)
    if bad:
        with pytest.raises(m.Blocked):
            m.doctor(tmp_path, "sha")
    else:
        assert m.doctor(tmp_path, "sha")["ear_admitted"] is False
    assert not any(x in a for a in calls for x in ("run", "start", "create", "pull", "enable"))
