import io
import json
import sys
import tarfile
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "account-runtime"))
try:
    import enrollment_paths
    import fresh_provision_loop
    import host_bundle
finally:
    del sys.path[:2]


@pytest.mark.parametrize("mode", [0o040775, 0o120755, 0o100755])
def test_root_destination_refuses_unsafe_ancestor(monkeypatch, mode):
    def inspect(p):
        return SimpleNamespace(st_uid=0, st_gid=0, st_mode=mode if p.name == "unsafe" else 0o040755)

    monkeypatch.setattr(Path, "lstat", inspect)
    with pytest.raises(ValueError, match="unsafe destination directory"):
        enrollment_paths.check_dirs(Path("/unsafe/new"), may_create=True)


def test_handoff_deterministic_and_not_a_secret_export(tmp_path):
    repo = HERE.parent.parent
    host = tmp_path / "host"
    (host / "lanes").mkdir(parents=True)
    (host / "slot").mkdir()
    py = tmp_path / "mapped-release/rootfs/usr/bin/python3"
    py.parent.mkdir(parents=True)
    py.touch()
    (host / "inventory.json").write_text("privileged-secret-do-not-include")
    site = {"name": "ear-001122334455", "reserved_ports": [22, 443]}
    a = host_bundle.prepare(repo, tmp_path, site, 51903)
    assert a == host_bundle.prepare(repo, tmp_path, site, 51903) and a["applied"] is False
    data = (host / "enrollment.tar").read_bytes()
    assert b"privileged-secret-do-not-include" not in data
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        doc = tar.extractfile("settings.json")
        assert doc is not None
        assert json.load(doc)["reserved_ports"] == [22, 443, 51903]
        assert all(not x.issym() and x.isfile() and "/" not in x.name for x in tar)
    with pytest.raises(ValueError, match="drift"):
        host_bundle.prepare(repo, tmp_path, site, 51904)


@pytest.mark.parametrize(
    "reply", [(0, '{"status":"degraded"}'), (1, '{"status":"done"}'), (0, "[true]"), (0, "")]
)
def test_account_loop_never_retries_an_unknown_result(reply):
    count = []

    def call(argv, **_):
        assert not count
        count.append(argv)
        return SimpleNamespace(returncode=reply[0], stdout=reply[1])

    assert fresh_provision_loop.loop(["test"], Event(), execute=call) == 1 and len(count) == 1


def test_account_loop_command_cannot_dispatch(tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    argv = fresh_provision_loop.command(host)
    assert "--serve" not in argv and "--provision-only" in argv and "--once" in argv
    assert argv[argv.index("--config") + 1] == str(host / "account-only.json")
