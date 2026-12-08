"""Real temporary path/socket metadata, synthetic daemon info; never launches Docker."""

import json
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import fresh_docker_target as pin
    import provision_local as local
finally:
    sys.path.pop(0)


pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux rootless Docker metadata")


@pytest.fixture
def selected(tmp_path, monkeypatch):
    monkeypatch.setattr(pin, "_HOST", os.geteuid())
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    client = root / "selected-client"
    client.write_bytes(b"not executable code; only a metadata fixture")
    client.chmod(0o700)
    sock = root / "selected.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            listener.bind(f"/proc/self/fd/{fd}/{sock.name}")
        finally:
            os.close(fd)
        sock.chmod(0o660)
        binding = pin.capture_fresh_docker(client, sock, "test-fresh-host")
        reply = SimpleNamespace(returncode=0, stdout='["name=rootless"]\nnull\n"test-fresh-host"')
        command = Mock(return_value=reply)
        monkeypatch.setattr(local, "_command", command)
        monkeypatch.setattr(local, "_octopus_paths", lambda *_: pytest.fail("legacy discovery"))
        monkeypatch.setenv("DOCKER_HOST", "tcp://must-not-select.invalid")
        yield binding, client, sock, command


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "stale-cli",
        "stale-socket",
        "wrong-name",
        "userns",
        "system",
        "disposable",
        "rebind-after-info",
    ],
)
def test_exact_fresh_endpoint_and_daemon_identity(selected, fault):
    binding, client, sock, command = selected
    if fault == "stale-cli":
        client.chmod(0o755)
    elif fault == "stale-socket":
        sock.chmod(0o600)
    elif fault == "wrong-name":
        binding["daemon_name"] = "not-this-host"
    elif fault in {"userns", "system", "disposable"}:
        security = [] if fault == "system" else ["name=rootless"]
        if fault == "userns":
            security.append("name=userns")
        labels = [local._ROOTLESS_TEST_DAEMON_LABEL] if fault == "disposable" else None
        command.return_value.stdout = "\n".join(
            json.dumps(v) for v in (security, labels, "test-fresh-host")
        )
    elif fault == "rebind-after-info":

        def drift(*args, **kwargs):
            # Change ctime/metadata during the command. End-of-call verification refuses.
            sock.chmod(0o600)
            return command.return_value

        command.side_effect = drift
    if fault is not None:
        with pytest.raises(RuntimeError):
            local._broker_target("octopus-rootless", fresh=binding)
        assert command.call_count == (0 if fault.startswith("stale") else 1)
    else:
        target = local._broker_target("octopus-rootless", fresh=binding)
        assert target.fresh and target.client == client and target.socket == sock
        assert command.call_args.args[0][:6] == [
            str(client),
            "--config",
            "/proc/self/fd",
            "--host",
            "unix://" + str(sock),
            "info",
        ]
        assert command.call_args.kwargs["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        command.reset_mock()
        sock.chmod(0o600)
        with pytest.raises(RuntimeError):
            local._docker("start", "not-run", target=target)
        command.assert_not_called()


@pytest.mark.parametrize("reported", ["host-fixture", "different-daemon", "", None])
def test_default_daemon_name_first_connect_uses_independent_hostname(
    selected, monkeypatch, reported
):
    _, client, sock, command = selected
    monkeypatch.setattr(pin, "gethostname", lambda: "host-fixture")
    binding = pin.capture_fresh_docker(client, sock)
    assert binding["daemon_name"] == "host-fixture" and not command.called
    command.return_value.stdout = "\n".join(
        json.dumps(v) for v in (["name=rootless"], None, reported)
    )
    if reported == "host-fixture":
        assert local._broker_target("octopus-rootless", fresh=binding).fresh
    else:
        with pytest.raises(RuntimeError):
            local._broker_target("octopus-rootless", fresh=binding)
    assert command.call_count == 1


@pytest.mark.parametrize(
    "fault",
    [
        "cli-link",
        "socket-link",
        "parent-link",
        "directory",
        "socket-mode",
        "cli-mode",
        "cli-hardlink",
        "parent-mode",
        "relative",
        "name",
        "uid",
    ],
)
def test_refuse_untrusted_selector_before_docker(selected, monkeypatch, fault):
    _, client, sock, command = selected
    name = "test-fresh-host"
    if fault in {"cli-link", "socket-link", "parent-link"}:
        path = {"cli-link": client, "socket-link": sock, "parent-link": sock.parent}[fault]
        other = path.rename(path.with_name("original"))
        path.symlink_to(other)
    elif fault == "directory":
        client = client.parent
    elif fault == "socket-mode":
        sock.chmod(0o666)
    elif fault == "cli-mode":
        client.chmod(0o775)
    elif fault == "cli-hardlink":
        os.link(client, client.with_suffix(".alias"))
    elif fault == "parent-mode":
        sock.parent.chmod(0o777)
    elif fault == "relative":
        client = Path("bin/docker")
    elif fault == "name":
        name = "bad\nselector"
    elif fault == "uid":
        monkeypatch.setattr(pin, "_HOST", os.geteuid() + 1)
    with pytest.raises((ValueError, OSError)):
        pin.capture_fresh_docker(client, sock, name)
    command.assert_not_called()
