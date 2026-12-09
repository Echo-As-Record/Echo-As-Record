"""Transaction-bound directory publication. Never contacts a Docker daemon or live site."""

import errno
import importlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.resolve()))
cut = importlib.import_module("earlink_cutover")
TX = "a" * 64
NAMES = ("device-exchange", "mapped/device-rpc", "mapped/layout-config")
CFG = {"server": {"external_https_origin": "https://synthetic.invalid"}}


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "site"
    root.mkdir(mode=0o700)
    (root / "private").mkdir(mode=0o700)
    (root / "private/mapped").mkdir(mode=0o700)
    return root


def paths(root):
    result = {}
    for name in NAMES:
        dest = root / "private" / name
        result[name] = dest.with_name(f".earlink-stage-{TX}-{dest.name}"), dest
    return result


def check_stage_call(root, args, data):
    assert args[:4] == ("run", "--rm", "--pull=never", "-i") and json.loads(data) == CFG
    assert "--user=0:0" in args and "--cap-drop=ALL" in args
    assert {a for a in args if a.startswith("--cap-add=")} == {
        "--cap-add=CHOWN",
        "--cap-add=DAC_OVERRIDE",
    }
    mounts = [args[i + 1] for i, arg in enumerate(args) if arg == "--mount"]
    expect = [
        f"type=bind,source={source},target=/new/{name}" for name, (source, _) in paths(root).items()
    ]
    assert mounts == [
        *expect,
        f"type=bind,source={Path(cut.container_setup.__file__).resolve()},target=/setup.py,readonly",
    ]
    for source, dest in paths(root).values():
        assert not dest.exists() and not any(source.iterdir())
    assert args[-4:] == ("-IB", "-c", cut._STAGE, TX)


@pytest.fixture
def staged(site, monkeypatch):
    # Exercise ordinary local ownership here; the separate namespace case uses real DAC.
    monkeypatch.setattr(cut, "_API_OWNER", os.getuid())

    def engine(*args, data):
        check_stage_call(site, args, data)

    return cut.stage(site, engine, "image", TX, CFG)


def test_publishes_same_inodes_and_resumes_each_rename(site, staged):
    siblings = paths(site)
    for name, (source, dest) in siblings.items():
        assert cut.check_staged(site, staged, TX) == siblings
        cut.rename_new(source, dest)  # each possible interrupted prefix
        assert cut.statpin(dest) == staged["dirs"][name]
    calls = []
    cut.publish_dirs(site, lambda *args: calls.append(args), staged, "image")
    assert len(calls) == 1 and "--user=10001:10001" in calls[0]


@pytest.mark.parametrize(
    "fault",
    ["legacy", "transaction", "keys", "pin", "both", "neither", "replaced", "symlink", "mode"],
)
def test_rejects_invalid_replay_before_any_publish(site, staged, fault):
    src, dst = paths(site)["mapped/device-rpc"]
    if fault == "legacy":
        staged.clear()
        staged.update(scratch=".earlink-stage-" + "a" * 32, dirs={})
    elif fault == "transaction":
        staged["generation"] = "b" * 64
    elif fault == "keys":
        del staged["dirs"]["mapped/layout-config"]
    elif fault == "pin":
        staged["dirs"]["mapped/device-rpc"][1] += 1
    elif fault == "both":
        dst.mkdir(mode=0o700)
    elif fault == "neither":
        src.rename(src.with_name("parked"))
    elif fault == "replaced":
        src.rename(src.with_name("parked"))
        src.mkdir(mode=0o700)
    elif fault == "symlink":
        src.rename(src.with_name("parked"))
        src.symlink_to(src.with_name("parked"))
    elif fault == "mode":
        src.chmod(0o755)
        staged["dirs"]["mapped/device-rpc"] = cut.statpin(src)
    with pytest.raises(ValueError):
        cut.check_staged(site, staged, TX)
    assert not paths(site)["device-exchange"][1].exists()


@pytest.mark.parametrize("dest", [False, True])
def test_never_adopts_a_preexisting_stage_or_destination(site, dest):
    p = paths(site)["mapped/layout-config"][int(dest)]
    p.mkdir(mode=0o700)
    (p / "foreign").write_text("unchanged")
    with pytest.raises(ValueError):
        cut.stage(site, lambda *a, **k: pytest.fail("called helper"), "image", TX, CFG)
    assert (p / "foreign").read_text() == "unchanged" and not paths(site)["device-exchange"][
        0
    ].exists()


def test_execute_refuses_legacy_wal_before_done_or_transfer(site, monkeypatch):
    m = importlib.import_module("migrate_earlink")
    monkeypatch.setenv("HOME", str(site.parent))
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(m.os, "getegid", lambda: 1000)
    host = site / "host"
    host.mkdir(mode=0o700)
    name = "ear-" + m.hashlib.sha256(os.fsencode(site)).hexdigest()[:12]
    installed = {"site": {"root": str(site), "name": name}, "lock": {}, "docker": {}}
    opts = {
        "old_api": ["1" * 64, "sha256:" + "2" * 64],
        "old_generation": "3" * 64,
        "old_seal_sha": "4" * 64,
        "api_image": "sha256:" + "5" * 64,
        "worker_image": "sha256:" + "6" * 64,
    }
    wal = {
        **opts,
        "version": 1,
        "root": str(site),
        "receipt": installed,
        "generation": TX,
        "staged": {"scratch": ".earlink-stage-" + "a" * 32, "dirs": {}},
    }
    for p, data in [(site / "installed.json", installed), (host / m.WAL, wal)]:
        m.core.write_new(p, data)
    monkeypatch.setattr(m, "fence", lambda *a: None)
    monkeypatch.setattr(m.ui, "locks", lambda *a: nullcontext())
    monkeypatch.setattr(m.ui, "Engine", lambda *a: object())
    monkeypatch.setattr(m, "transfer", lambda *a: pytest.fail("transferred legacy WAL"))
    with pytest.raises(ValueError):
        m.execute(
            SimpleNamespace(
                state=site,
                old_container=opts["old_api"][0],
                old_image=opts["old_api"][1],
                **{k: v for k, v in opts.items() if k != "old_api"},
            )
        )


def test_real_rootless_stage_and_same_parent_publish(site, tmp_path):
    # Run the actual stage writer with three bind mounts in a disposable user + mount namespace.
    # Host publication runs as the ordinary test UID, without any capability in that namespace.
    ns = [
        "unshare",
        "--user",
        "--map-auto",
        "--map-root-user",
        "--mount",
        "--propagation",
        "private",
        "--",
    ]
    if os.getuid() == 0 or any(not shutil.which(cmd) for cmd in ("unshare", "mount", "setpriv")):
        pytest.skip("requires an ordinary Linux user with rootless subordinate IDs")
    probe = subprocess.run(
        [
            *ns,
            sys.executable,
            "-IB",
            "-c",
            "from pathlib import Path;"
            "print(Path('/proc/self/uid_map').read_text(),Path('/proc/self/gid_map').read_text())",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode or probe.stdout.split().count("100000") != 2:
        pytest.skip("required rootless UID/GID map unavailable")
    view = tmp_path / "view"
    view.mkdir()
    siblings = paths(site)

    def engine(*args, data):
        check_stage_call(site, args, data)
        code = cut._STAGE.replace('"/setup.py"', repr(cut.container_setup.__file__)).replace(
            "'/new'", repr(str(view))
        )
        mount_code = """import os,sys,json,subprocess
from pathlib import Path
for src, dst in json.loads(sys.argv[1]):
 p=Path(dst);p.mkdir(parents=True);subprocess.run(['mount','--bind',src,dst],check=True)
os.execvp('setpriv',['setpriv','--bounding-set=-all,+chown,+dac_override',sys.executable,'-IB','-c',sys.argv[2],sys.argv[3]])"""
        pairs = [(str(p), str(view / n)) for n, (p, _) in siblings.items()]
        subprocess.run(
            [*ns, sys.executable, "-IB", "-c", mount_code, json.dumps(pairs), code, TX],
            input=data,
            text=True,
            check=True,
        )

    try:
        staged = cut.stage(site, engine, "image", TX, CFG)
        rpc, final = siblings["mapped/device-rpc"]
        assert cut.statpin(rpc)[2:] == [110000, 110000, 0o40700]
        with pytest.raises(OSError) as e:
            cut.rename_new(rpc, site / "cross-parent")
        assert e.value.errno == errno.EACCES
        calls = []
        cut.publish_dirs(site, lambda *args: calls.append(args), staged, "image")
        assert len(calls) == 1 and cut.statpin(final) == staged["dirs"]["mapped/device-rpc"]
        assert all(cut.statpin(dest) == staged["dirs"][n] for n, (_, dest) in siblings.items())
    finally:
        # Restore ownership only inside this private test tree for pytest's temporary cleanup.
        assert site.resolve().parent == tmp_path.resolve() and site.name == "site"
        subprocess.run(
            [
                *ns,
                sys.executable,
                "-IB",
                "-c",
                "import os,sys;from pathlib import Path;"
                "p=Path(sys.argv[1]);[os.chown(x,0,0,follow_symlinks=False) for x in p.rglob('*')]",
                str(site),
            ],
            check=True,
        )
