"""Private pipe and lease tests, not a deployment or a mapped-kernel timing test."""

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HOST = Path(__file__).resolve().parents[1] / "deploy/account-runtime"
sys.path.insert(0, str(HOST))
try:
    import warm_mapped_helpers as warm
finally:
    sys.path.pop(0)

_BOOT = (
    "import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
    'runpy.run_path(sys.argv.pop(1),run_name="__main__")'
)


def command(worker, *args):
    return (sys.executable, "-I", "-B", "-c", _BOOT, str(HOST), str(worker), *map(str, args))


def test_real_directory_snapshot_in_single_use_child(tmp_path):
    from ear_api.account_directory import AccountDirectory

    store = tmp_path / "accounts.json"
    store.parent.chmod(0o700)
    directory = AccountDirectory(store)
    owner = directory.bootstrap(subject="alpha").credential
    argv = command(HOST / "managed_directory_worker.py", store)
    req = b'{"v":1,"op":"snapshot"}\n'
    cold = subprocess.run(argv, input=req, capture_output=True, timeout=8, check=True)
    assert json.loads(cold.stdout)["result"] == [["alpha", "active", "uninitialized"]]
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env={warm._PROOF: "1" * 64}, bufsize=0
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(b"\0")
        proof = warm._read(proc.stdout.fileno(), 80, time.monotonic() + 8, eof=False)
        assert proof == bytes.fromhex("1" * 64) + warm._root_ids(Path("/"))
        # Crucially, do this AFTER the worker is warm; it must read the new state.
        directory.create(owner, subject="beta")
        out, _ = proc.communicate(b"G" + req, timeout=8)
        assert proc.returncode == 0
        assert json.loads(out)["result"] == [
            ["alpha", "active", "uninitialized"],
            ["beta", "active", "uninitialized"],
        ]


def synthetic_pool(tmp_path, monkeypatch, *, failure=False, wrong_proof=False):
    marker = tmp_path / "calls"
    child = tmp_path / "fixed.py"
    child.write_text("""import os,sys
from pathlib import Path
from warm_mapped_helpers import worker_entry
os.environ['EAR_FIXED_HELPER_PROOF'] = sys.argv[1]
def action():
    request=sys.stdin.buffer.read(257)
    with Path(sys.argv[2]).open('a') as f: f.write(str(os.getpid())+'\\n')
    sys.stdout.buffer.write(request)
    return int(sys.argv[3])
raise SystemExit(worker_entry(action))
""")
    stamp: list[tuple[tuple[str, ...], bytes]] = [((), warm._root_ids(Path("/")))]
    monkeypatch.setattr(warm, "_snapshot", lambda *args: stamp[0])
    config, spec = "synthetic", "fixed"
    proof = hashlib.sha256(repr((config, spec)).encode()).hexdigest()
    argv = command(child, "0" * 64 if wrong_proof else proof, marker, int(failure))
    pool = object.__new__(warm.WarmPool)
    pool.path, pool.specs = tmp_path, {argv: spec}
    monkeypatch.setattr(pool, "config", config, raising=False)
    pool.idle, pool.owner, pool.token = {}, None, None
    return pool, argv, marker, stamp


def test_generation_drift_prevents_payload_and_no_unrequested_work(tmp_path, monkeypatch):
    pool, argv, marker, stamp = synthetic_pool(tmp_path, monkeypatch)
    with pool:
        assert pool.supports(argv) and not pool.supports((*argv, "anything"))
        stamp[0] = (("replacement",), stamp[0][-1])
        with pytest.raises(ValueError):
            pool.exchange(argv, b"a", timeout=5, reply_limit=32)
    assert not marker.exists()
    assert warm.active_pool.get() is None


@pytest.mark.parametrize("case", ["normal", "bad_proof", "lost_success", "oversize", "idle_eof"])
def test_oneshot_no_reuse_no_replay(tmp_path, monkeypatch, case):
    pool, argv, marker, _ = synthetic_pool(
        tmp_path, monkeypatch, failure=case == "lost_success", wrong_proof=case == "bad_proof"
    )
    pids = []
    with pool:
        _, p = pool.idle[argv]
        if case == "normal":
            for data in (b"test-a", b"test-b"):
                pids.append(pool.idle[argv][1].pid)
                assert pool.exchange(argv, data, timeout=5, reply_limit=16) == data
        elif case != "idle_eof":
            with pytest.raises(ValueError):
                pool.exchange(argv, b"test", timeout=5, reply_limit=1 if case == "oversize" else 16)
    assert p.poll() is not None
    if case in ("idle_eof", "bad_proof"):
        assert not marker.exists()
    else:
        children = marker.read_text().splitlines()
        assert len(children) == (2 if case == "normal" else 1)
        if case == "normal":
            assert len(set(pids)) == len(set(children)) == 2
            assert not {str(p) for p in pids}.intersection(children)


def test_permit_revoked_before_send(tmp_path, monkeypatch):
    pool, argv, marker, _ = synthetic_pool(tmp_path, monkeypatch)
    with pool, pytest.raises(ValueError):
        pool.exchange(argv, b"write", timeout=5, reply_limit=16, permit=lambda: False)
    assert not marker.exists()


def test_snapshot_rechecks_source_and_assembly(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(HOST))
    import octopus_mapped_launcher as launch

    rootfs, source, config_path = (tmp_path / s for s in ("bundle", "source", "assembly.json"))
    rootfs.mkdir()
    source.mkdir(mode=0o700)
    config_path.write_text("{}")
    bundle = rootfs / "opt/ear-c32"
    bundle.mkdir(parents=True)
    (rootfs / "usr").mkdir()
    (rootfs / "etc").mkdir()
    for name in ("warm_mapped_helpers.py", "managed_directory_worker.py"):
        (bundle / name).write_text("# synthetic")
    cfg = SimpleNamespace(
        host_script=launch.__file__,
        host_python=sys.executable,
        rootfs=str(rootfs),
        rootfs_pin=launch.InodePin.capture(rootfs.stat()),
    )
    binding = SimpleNamespace(source=str(source), pin=launch.InodePin.capture(source.stat()))
    spec = SimpleNamespace(binds=(binding,), entrypoint="/opt/ear-c32/managed_directory_worker.py")
    monkeypatch.setattr(launch, "HOST_ID", os.getuid())
    monkeypatch.setattr(launch, "load_assembly", lambda _: cfg)
    monkeypatch.setattr(launch, "_check_network", lambda _: None)
    monkeypatch.setattr(launch, "_check_host_code", lambda _: None)
    first = warm._snapshot(config_path, cfg, spec)
    (source / "mutable").write_text("changes are allowed")
    assert warm._snapshot(config_path, cfg, spec) == first
    (bundle / "warm_mapped_helpers.py").write_text("# changed")
    assert warm._snapshot(config_path, cfg, spec) != first
    # Preserve original inode by renaming it inside this disposable fixture.
    source.rename(tmp_path / "old-source")
    source.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        warm._snapshot(config_path, cfg, spec)


@pytest.mark.parametrize(
    "extra,ro,allowed",
    [
        (None, True, True),
        ("api-run", True, True),
        ("api-run", False, False),
        ("another-run", True, False),
    ],
)
def test_layout_allows_only_known_extra_readonly_root(extra, ro, allowed):
    from types import SimpleNamespace

    targets = {
        n: n not in {"directory", "registry", "resources"}
        for n in ("directory", "api-config", "storage-sockets", "policy", "registry", "resources")
    }
    if extra:
        targets[extra] = ro
    spec = SimpleNamespace(
        operation="layout",
        subject=None,
        extra_argv=("prepare", warm._CONFIG),
        entrypoint="/opt/ear-c32/mapped_lane_layout.py",
        arguments=("prepare", warm._CONFIG),
        binds=tuple(
            SimpleNamespace(target="/ear-c32/" + n, read_only=v) for n, v in targets.items()
        ),
    )
    assert warm._allowed(spec) is allowed


def test_fixed_selectors_reject_extra_scope(monkeypatch):
    monkeypatch.syspath_prepend(str(HOST))
    from types import SimpleNamespace

    base = SimpleNamespace(
        operation="directory",
        subject=None,
        extra_argv=(),
        entrypoint="/opt/ear-c32/managed_directory_worker.py",
        arguments=("/ear-c32/directory/accounts.json",),
        binds=(SimpleNamespace(target="/ear-c32/directory", read_only=False),),
    )
    assert warm._allowed(base)
    for change in (
        {"operation": "recording"},
        {"subject": "alpha"},
        {"entrypoint": "/usr/bin/python"},
        {"arguments": ("/other",)},
        {"binds": ()},
        {"extra_argv": ("other",)},
    ):
        assert not warm._allowed(SimpleNamespace(**(vars(base) | change)))
