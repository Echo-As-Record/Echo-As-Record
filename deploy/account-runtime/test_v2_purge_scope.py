"""Fresh-only authority seams. No service, Docker or database invocation on this host."""

import hashlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fresh_provision_loop as loop
    import fresh_purge_broker as broker
    import fresh_purge_database as pg
    import v2_purge_scope as scope
    from managed_runtime import Report
    from provision_accounts import UnknownOutcome
finally:
    sys.path.pop(0)


@pytest.mark.parametrize("fault", [None, "api", "docker", "transport", "pg", "image", "cluster"])
def test_only_same_daemon_and_same_installed_database(tmp_path, monkeypatch, fault):
    state = tmp_path / "s"
    host = state / "host"
    host.mkdir(parents=True)
    name = "ear-" + hashlib.sha256(os.fsencode(state)).hexdigest()[:12]
    ident, image = "4" * 64, "sha256:" + "1" * 64
    pinned = {"daemon_name": "selected"}
    d = {
        "containers": {"api": ["api", "image"], "pg": [ident, image]},
        "site": {"name": name},
        "docker": {"target": pinned},
    }
    transport = {"version": 1, "pg": ident, "port": 35231}
    if fault == "api":
        d["containers"]["api"][0] = "other"
    elif fault == "docker":
        d["docker"]["target"] = {"daemon_name": "different"}
    elif fault == "transport":
        transport["port"] = 35232
    elif fault == "pg":
        transport["pg"] = "3" * 64
    monkeypatch.setattr(
        scope,
        "read_document",
        lambda p: {state / "installed.json": d, host / "pg-transport.json": transport}[p],
    )
    monkeypatch.setattr(
        scope.local, "admin_dsn", lambda _: "host=127.0.0.1 port=35231 user=postgres"
    )
    t = SimpleNamespace(fresh=True)
    b = SimpleNamespace(
        version=2,
        lifecycle_profile="account-purge-v1",
        api_image_id="image",
        api_container_id="api",
        fresh_docker=SimpleNamespace(model_dump=lambda **_: pinned),
    )
    view = SimpleNamespace(binding=b, docker_target=lambda: t)
    cmds = []

    def docker(*argv, target):
        assert target is t
        cmds.append(argv)
        if argv[0] == "inspect":
            assert argv[-1] == ident
            row = f"{ident} {image if fault != 'image' else 'wrong'} true none {name}"
        else:
            assert argv[:2] == ("exec", ident) and "pg_control_system()" in argv[-1]
            row = "err" if fault == "cluster" else "123456"
        return SimpleNamespace(returncode=0, stdout=row + "\n")

    monkeypatch.setattr(scope.local, "_docker", docker)
    inv = SimpleNamespace(managed_runtime_resources_directory=host / "lanes")
    if fault:
        with pytest.raises(UnknownOutcome):
            scope.database_cluster(view, inv)
        if fault in {"api", "docker", "transport", "pg"}:
            assert not cmds
    else:
        assert scope.database_cluster(view, inv) == "123456" and len(cmds) == 2


def test_broker_target_cannot_fall_back_and_pg_connection_reproves_cluster(monkeypatch):
    inv = SimpleNamespace(nats_docker_mode="octopus-rootless")
    t = SimpleNamespace(mode="octopus-rootless", fresh=True)
    verified = Mock()
    monkeypatch.setattr(broker.local, "_check_octopus_target", verified)
    monkeypatch.setattr(broker.local, "_broker_target", lambda *_: pytest.fail("legacy target"))
    adapter = broker.FreshBroker(inv, target=t)
    assert adapter._target() is t
    verified.assert_called_once_with(t)
    t.fresh = False
    with pytest.raises(UnknownOutcome):
        adapter._target()
    conn = Mock()
    from contextlib import nullcontext

    monkeypatch.setattr(pg.psycopg, "connect", lambda *_, **kw: nullcontext(conn))
    monkeypatch.setattr(pg.local, "admin_dsn", lambda _: "fixture")
    db = pg.FreshDatabase(inv, cluster="123")
    conn.execute.return_value.fetchone.return_value = ("different",)
    with pytest.raises(UnknownOutcome), db._connection():
        pytest.fail("foreign connection exposed")
    conn.execute.return_value.fetchone.return_value = ("123",)
    with db._connection() as allowed:
        assert allowed is conn


@pytest.mark.parametrize(
    "code,dirty,retry", [(75, False, True), (1, False, False), (75, True, False)]
)
def test_only_authenticated_contention_result_is_retriable(code, dirty, retry):
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    report = asdict(Report("offline_lock_busy"))
    if dirty:
        report["provisioning"] = {"x": "unknown"}
    execute = Mock(return_value=SimpleNamespace(returncode=code, stdout=json.dumps(report)))
    assert loop.loop(["fixture"], stop, execute=execute) == (0 if retry else 1)
    assert stop.wait.called is retry
