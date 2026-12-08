"""Local stdio/fork and synthetic Docker metadata; never connect to Docker."""

import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parents[1] / "deploy/account-runtime"
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_runtime as m
    import warm_api_probe as w
    from test_octopus_mapped_runtime import api as api
    from test_octopus_mapped_runtime import fresh as fresh
    from test_octopus_mapped_runtime import no_live_transports as no_live_transports
    from test_octopus_mapped_runtime import production as production
finally:
    sys.path.pop(0)


@pytest.fixture
def warm():
    session = w.WarmProbe()
    try:
        yield session
    finally:
        session.close()


def program(path, extra=""):
    # Simulate only procfs container PID 1 visibility and a tiny config. The
    # actual child, bounded stdio, reading the file and alerts are exercised.
    definitions = (
        """
import json,os,sys,types
from pathlib import Path
path=Path(sys.argv[1])
def samefile(a,b):
    ns=b.rsplit('/',1)[1]
    return a=='/proc/self/ns/'+ns and b=='/proc/1/ns/'+ns and path.read_text()!=ns
os.path.samefile=samefile
def probe():
    return {'value': path.read_text(), 'directory': '/ear-c32/directory/accounts.json'}
"""
        + extra
    )
    return (sys.executable, "-I", "-B", "-c", w.worker_script(definitions), str(path))


def test_live_frames_recheck_and_replace_generation(tmp_path, warm):
    path = tmp_path / "config"
    path.write_text("before")
    command = program(path)
    assert warm.query(1, command)[0]["value"] == "before"
    original = warm._proc
    path.write_text("after")
    assert warm.query(1, command)[0]["value"] == "after"
    assert warm._proc is original
    assert warm.query(2, command)[0]["value"] == "after"
    assert original.poll() == 0
    proc = warm._proc
    warm.close()
    assert proc.poll() == 0


@pytest.mark.parametrize("ns", ["mnt", "pid", "net", "user"])
def test_warm_namespace_drift_fails_and_closes(tmp_path, warm, ns):
    path = tmp_path / "config"
    path.write_text("before")
    command = program(path)
    warm.query(1, command)
    old = warm._proc
    path.write_text(ns)
    with pytest.raises(EOFError):
        warm.query(1, command)
    assert old.poll() is not None and warm._proc is None


@pytest.mark.parametrize(
    "reply",
    [
        "print('[]',flush=True)",
        "print('x' * 16385,flush=True)",
        "print('null\\nnull',flush=True)",
        "print('[\"old\",{}]',flush=True)",
    ],
)
def test_protocol_rejects_malformed_or_stale_reply(warm, reply):
    with pytest.raises(ValueError):
        warm.query(1, (sys.executable, "-I", "-c", "input();" + reply))
    assert warm._proc is None


def test_timeout_does_not_retry(warm, monkeypatch):
    monkeypatch.setattr(w, "_TIMEOUT", 0.15)
    with pytest.raises(TimeoutError):
        warm.query(1, (sys.executable, "-I", "-c", "import time; input(); time.sleep(3)"))
    assert warm._proc is None


def test_status_only_reads_fixed_path_and_rechecks_view(tmp_path, warm):
    path = tmp_path / "config"
    path.write_text("before")
    command = program(
        path,
        """
def status(file, subject):
    assert file == Path('/ear-c32/directory/accounts.json')
    if subject=='changed': path.write_text('changed')
    return {'marker':subject+':'+path.read_text()}
sys.modules['ear_api.directory_probe']=types.SimpleNamespace(probe_status=status)
""",
    )
    assert warm.query(1, command, subject="abc")[1] == {"marker": "abc:before"}
    path.write_text("after")
    assert warm.query(1, command, subject="other")[1] == {"marker": "other:after"}
    with pytest.raises(ValueError):
        warm.query(1, command, subject="abc\nelse")
    with pytest.raises(EOFError):
        warm.query(1, command, subject="changed")


def test_fixed_listing_protocol(tmp_path, warm):
    path = tmp_path / "config"
    path.write_text("before")
    command = program(
        path,
        """
def listing(file, op):
    assert file == Path('/ear-c32/directory/accounts.json')
    return {'op':op, 'row':path.read_text()}
sys.modules['ear_api.directory_probe']=types.SimpleNamespace(
    probe_status=None, probe_listing=listing)
""",
    )
    for op in ("snapshot", "pending_initializations"):
        path.write_text(op)
        assert warm.query(1, command, listing=op)[1] == {"op": op, "row": op}
    cursor = "96." + "a" * 64
    assert warm.query(1, command, listing=f"snapshot:{cursor}")[1]["op"] == f"snapshot:{cursor}"
    for args in (
        {"listing": "finish_initialization"},
        {"listing": "snapshot", "subject": "x"},
        {"listing": "snapshot:1.foo"},
    ):
        with pytest.raises(ValueError):
            warm.query(1, command, **args)


def test_status_discarded_on_second_inspect_drift_and_404_503(fresh, monkeypatch):
    p, api = fresh
    transport = Mock()
    monkeypatch.setattr(m.local, "_check_octopus_target", Mock())
    directory = m.assemble(p.inventory, p.path, p.binding, warm=transport).directory

    def get(reply):
        transport.query.return_value = [api.info, reply]
        return directory.runtime_status("synthetic")

    ok = {"v": 1, "op": "runtime_status", "result": ["active", "pending"]}
    assert get(ok) == ("active", "pending")
    assert [c[:2] for c in api.calls] == [("container", "inspect")] * 2
    assert transport.query.call_args.kwargs == {"subject": "synthetic"}
    assert "synthetic" not in transport.query.call_args.args[1]
    for status, reply in [
        (404, {"v": 1, "error": "not_found"}),
        (503, {"v": 1, "error": "unavailable"}),
        (503, {"v": True, "error": "not_found"}),
        (503, dict(ok, result=["x", "ready"])),
    ]:
        with pytest.raises(m.GatewayError) as e:
            get(reply)
        assert e.value.status == status
    api.calls.clear()
    api.after = deepcopy(api.inspect)
    api.after["state"]["Pid"] += 1
    with pytest.raises(m.GatewayError) as e:
        get(ok)
    assert e.value.status == 503
    assert [c[:2] for c in api.calls] == [("container", "inspect")] * 2
    transport.close.assert_called()
