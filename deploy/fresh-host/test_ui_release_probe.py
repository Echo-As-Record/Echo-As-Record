"""Release probe contracts: aggregate-only output, no writes, safe failure, explicit candidate."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "account-runtime")]
try:
    import install
    import ui_release_probe as probe
finally:
    del sys.path[:2]


def _rows():
    names = ("owner", "member", "deleted")
    return [
        dict(
            subject=x,
            role="admin" if x == "owner" else "user",
            state="removed" if x == "deleted" else "active",
            revision=1,
            **({"purge_state": "completed"} if x == "deleted" else {}),
        )
        for x in names
    ]


def test_aggregate_accepts_uninitialized_and_historical_purge_not_a_live_lane():
    rows = _rows()
    runtime = [
        ("owner", "active", "uninitialized"),
        ("member", "active", "ready"),
        ("deleted", "removed", "ready"),
    ]
    info = probe._project(rows, runtime)
    assert info == probe._project(rows[::-1], runtime[::-1])
    assert (info["accounts"], info["lanes"], info["completed"]) == (3, 1, 1)
    assert info["lanes_digest"] == probe._digest(["member"])
    assert "member" not in json.dumps(info)


@pytest.mark.parametrize(
    "case",
    [
        "pending",
        "failed",
        "blocked",
        "outstanding",
        "unknown",
        "duplicate",
        "missing-owner",
        "mismatch",
    ],
)
def test_refuse_unfinished_or_ambiguous_account_state(case):
    rows = _rows()
    runtime = [
        ["owner", "active", "uninitialized"],
        ["member", "active", "ready"],
        ["deleted", "removed", "ready"],
    ]
    if case in ("pending", "failed"):
        rows[2]["purge_state"] = case
    if case in ("blocked", "outstanding", "unknown"):
        runtime[1][2] = {"blocked": "blocked", "outstanding": "pending", "unknown": "other"}[case]
    if case == "duplicate":
        rows.append(rows[1])
    if case == "missing-owner":
        rows[0]["role"] = "user"
    if case == "mismatch":
        runtime[2][1] = "active"
    with pytest.raises(ValueError):
        probe._project(rows, runtime)


def test_embedded_probe_error_never_prints_private_locals_or_errors():
    script = probe._script(probe._http, "(_ for _ in ()).throw(ValueError('synthetic-secret'))")
    r = subprocess.run(
        [sys.executable, "-IB", "-c", script], capture_output=True, text=True, check=True
    )
    assert "synthetic-secret" not in r.stdout + r.stderr and not r.stderr
    with pytest.raises(probe.ProbeRefused, match=r"private-http:0$"):
        probe._child("private-http", r.stdout)
    for f in (probe._http, probe._frozen):
        # Use an actual assertion inside our reviewed function. Only the original file's
        # numeric location is sent back, not arbitrary code, traceback, or field values.
        script = probe._script(f, "_project([{'subject': 'synthetic-secret'}],[])")
        r = subprocess.run(
            [sys.executable, "-IB", "-c", script], capture_output=True, text=True, check=True
        )
        n = json.loads(r.stdout)["error_line"]
        assert (
            r.stderr == ""
            and n > 0
            and "row[" in Path(probe.__file__).read_text().splitlines()[n - 1]
        )


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "candidate",
        "wrong-pair",
        "unhealthy",
        "drift",
        "unsafe-output",
        "peer-count",
        "digest",
        "sql-failure",
        "private-failure",
    ],
)
def test_live_contract_and_fixed_readonly_selectors(tmp_path, monkeypatch, case):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "ear-live-v2"
    root.mkdir()
    old = ["1" * 64, "sha256:" + "2" * 64]
    other = ["3" * 64, "sha256:" + "4" * 64]
    pair = other if case in ("candidate", "wrong-pair") else old
    site = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    argv = ["-I", "-B", "-c", install.SERVE, "serve-multiuser", "--config", install.API_CONFIG]
    env = ["EAR_API_ACCOUNT_PURGE=1", "EAR_API_LIFECYCLE_PROFILE=" + probe.PROFILE]
    info = dict(
        Id=pair[0],
        Image=pair[1],
        Name="/candidate" if case == "candidate" else "/" + site + "-api",
        Path=install.PY,
        Args=argv,
        Config=dict(Env=env, Labels={"ear.fresh.generation": site}),
        State={"Health": {"Status": "starting" if case == "unhealthy" else "healthy"}},
    )
    pg = ["5" * 64, "sha256:" + "6" * 64]
    gen = "a" * 64
    asset = "9" * 64
    receipt = dict(
        site=dict(root=str(root), name=site, lifecycle_profile=probe.PROFILE),
        docker={"target": {}},
        lock={"pin": 1},
        containers={"api": old, "pg": pg},
    )
    bind = dict(
        installation_mode="fresh",
        version=2,
        lifecycle_profile=probe.PROFILE,
        fresh_docker={},
        api_argv=argv,
        api_executable=install.PY,
        device_never_generation=gen,
        api_image_id=old[1],
        api_container_id="7" * 64 if case == "drift" else old[0],
    )
    helper = []
    cmds = []
    web = probe._project(
        _rows(),
        [
            ("owner", "active", "uninitialized"),
            ("member", "active", "ready"),
            ("deleted", "removed", "ready"),
        ],
    )
    physical = {k: web[k] for k in ("lanes", "completed", "lanes_digest", "completed_digest")}
    physical.update(databases=1, roles=1, lane_services=2, resources_digest="8" * 64)
    if case == "unsafe-output":
        physical["private"] = "synthetic-secret"
    if case == "peer-count":
        physical["databases"] = 0
    if case == "digest":
        web["completed_digest"] = "0" * 64

    def docker(*args):
        cmds.append(args)
        if args[0] == "inspect":
            return json.dumps([info])
        if args[0] == "exec":
            if case == "sql-failure":
                raise ValueError("synthetic-secret")
            assert args[1] == pg[0] and args[-1].startswith("SELECT system_identifier")
            return "12345"
        assert (
            args[0] == "run"
            and args[1:3] == ("--rm", "--pull=never")
            and "--network=none" in args
            and "--read-only" in args
        )
        assert (
            sum(str(a).startswith("type=bind") and str(a).endswith(",readonly") for a in args) == 3
        )
        return json.dumps({"error_line": 55} if case == "private-failure" else web)

    def run(argv):
        helper.extend(argv)
        assert argv[0] == root / "mapped-release/rootfs/usr/bin/python3"
        return json.dumps(physical)

    core = SimpleNamespace(
        read_private=lambda p: {
            "installed.json": receipt,
            "binding.json": bind,
            "pg-transport.json": {"pg": pg[0], "version": 1},
        }[p.name],
        check_live=lambda *_: None,
        run=run,
        mount=install.mount,
        PY=install.PY,
        BASE=install.BASE,
        _DEVICE_KEYS=install._DEVICE_KEYS,
        SERVE=install.SERVE,
        API_CONFIG=install.API_CONFIG,
    )
    monkeypatch.setattr(probe, "fresh_lock_fields", lambda *_: receipt["lock"])
    monkeypatch.setattr(probe, "_pins", lambda *_: None)
    monkeypatch.setattr(probe, "verify_genesis", lambda *_, admitted: gen if admitted else None)
    if case in ("ok", "candidate"):
        result = probe.live_probe(root, docker, core, pair, asset, check_name=case != "candidate")
        assert result == web | physical and "member" not in json.dumps(result)
    else:
        with pytest.raises(probe.ProbeRefused) as error:
            probe.live_probe(root, docker, core, pair, asset)
        assert "synthetic-secret" not in str(error.value)
        if case == "private-failure":
            assert str(error.value).endswith("private-http:55")
        if case in ("wrong-pair", "drift"):
            assert not cmds
