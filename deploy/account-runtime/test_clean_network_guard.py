"""Synthetic exact-port collection and fail-closed gate ordering; no root calls."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import clean_network_guard as m
from provision_accounts import Plan, UnknownOutcome, write_document


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root = tmp_path / "lanes"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(m, "ROOT", root)
    calls = []
    monkeypatch.setattr(
        m.subprocess,
        "run",
        lambda argv, **kw: calls.append((argv, kw)) or SimpleNamespace(returncode=0),
    )

    def add(subject, port):
        lane = root / subject
        lane.mkdir(mode=0o700)
        plan = Plan(
            subject=subject,
            claim="a" * 24,
            fingerprint="b" * 64,
            binding_token="x" * 43,
            pg_password="p" * 43,
            nats_token="n" * 43,
            storage_port=port,
            gateway_port=port + 1,
            nats_port=port + 2,
        )
        write_document(lane / "plan.json", plan.model_dump(mode="json"))
        return lane

    return root, calls, add


def test_claim_snapshot_chunking_preserves_all_complete_rows():
    rows = [f"{i:024x}:40000:40001:40002" for i in range(4000)]
    chunks = m._claim_chunks(reversed(rows))
    assert len(chunks) > 1 and max(map(len, chunks)) <= 32768
    assert ",".join(chunks).split(",") == rows
    assert m._claim_chunks([]) == ["-"]


def test_all_lanes_exact_no_secrets_or_nats(fixture):
    root, calls, add = fixture
    add("alice", 35000)
    add("bob", 36000)
    m.guard(root, register=True)
    assert [c[0][3] for c in calls] == ["set-local", "gate"]
    for argv, kw in calls:
        assert argv[4:] == ["--storage", "35000,36000", "--gateway", "35001,36001"]
        assert kw["env"] == {} and kw["close_fds"] and kw["timeout"] == 30
        assert kw["stdout"] == kw["stderr"] == m.subprocess.DEVNULL
        assert "p" * 43 not in repr(argv) and "n" * 43 not in repr(argv)


def test_empty_and_verify_only(fixture):
    root, calls, _ = fixture
    m.guard(root)
    assert calls[0][0][3:] == ["gate", "--storage", "", "--gateway", ""]


@pytest.mark.parametrize("damage", ["overlap", "subject", "missing", "symlink", "mode"])
def test_bad_plan_fails_before_root(fixture, damage):
    root, calls, add = fixture
    lane = add("alice", 35000)
    if damage == "overlap":
        add("bob", 35001)
    if damage == "subject":
        lane.rename(root / "other")
    if damage == "missing":
        (lane / "plan.json").unlink()
        (lane / "intent.json").write_text("{}")
    if damage == "symlink":
        (root / "bob").symlink_to(lane, target_is_directory=True)
    if damage == "mode":
        lane.chmod(0o777)
    with pytest.raises(UnknownOutcome):
        m.guard(root, register=True)
    assert not calls


@pytest.mark.parametrize("action", ["set-local", "gate"])
def test_controller_reject_is_not_trusted(fixture, monkeypatch, action):
    root, calls, add = fixture
    add("alice", 35000)

    def run(argv, **kw):
        calls.append(argv[3])
        return SimpleNamespace(returncode=int(argv[3] == action))

    monkeypatch.setattr(m.subprocess, "run", run)
    with pytest.raises(UnknownOutcome, match="clean network guard unavailable"):
        m.guard(root, register=True)
    assert calls == (["set-local"] if action == "set-local" else ["set-local", "gate"])


def test_v2_cannot_use_the_historic_clean_controller(fixture):
    root, calls, _ = fixture
    with pytest.raises(UnknownOutcome, match="refuses historical clean path"):
        m.guard(root, fresh=True, register=True)
    assert not calls


def test_other_installation_unchanged(fixture):
    root, calls, _ = fixture
    m.guard(root.parent / "not-clean", register=True)
    assert not calls


def test_explicit_fresh_requires_fixed_root_control_even_outside_old_path(fixture, monkeypatch):
    root, calls, add = fixture
    monkeypatch.setattr(m, "ROOT", root.parent / "legacy")
    add("alice", 35000)
    m.guard(root, register=True, fresh=True)
    assert [argv[3] for argv, _ in calls] == ["set-local", "gate"]
    for argv, _ in calls:
        assert argv[:3] == ["/usr/bin/sudo", "-n", m.FRESH_CONTROL]
        assert len(argv[4]) == 64 and argv[5] == "a" * 24 + ":35000:35001:35002"
        assert str(root) not in repr(argv)
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    with pytest.raises(UnknownOutcome):
        m.guard(root, fresh=True)


def test_registered_gateway_variant_survives_independent_restarts(fixture, monkeypatch):
    from octopus_mapped_backend import FreshGatewayServices, main
    from provision_accounts import Lane, read_document

    _, _, add = fixture
    path = add("alice", 35000)
    lane = Lane(Plan.model_validate(read_document(path / "plan.json")), path)
    assert FreshGatewayServices.argv(lane)[-2:] == ["--fresh-gateway", str(path)]
    calls = []
    monkeypatch.setattr(
        "octopus_mapped_backend.gateway_wrapper",
        lambda r, *, fresh_network: calls.append((r, fresh_network)) or 0,
    )
    assert main(["--fresh-gateway", str(path)]) == 0 and calls == [(path, True)]


def test_fresh_ready_attests_fresh_unit_argv(fixture, monkeypatch):
    import json

    import octopus_mapped_backend as backend
    from provision_accounts import Lane, read_document

    _, _, add = fixture
    path = add("alice", 35000)
    lane = Lane(Plan.model_validate(read_document(path / "plan.json")), path)
    actual = backend.FreshGatewayServices.argv(lane)

    def command(argv):
        if argv[0].endswith("systemctl"):
            result = (
                "LoadState=loaded\nActiveState=active\nKillMode=process\n"
                "TimeoutStopUSec=infinity\nSendSIGKILL=no\nMainPID=112\n"
            )
        elif "call" in argv:
            result = json.dumps({"data": ["/unit"]})
        else:
            result = json.dumps({"data": [[sys.executable, actual, False]]})
        return SimpleNamespace(returncode=0, stdout=result)

    monkeypatch.setattr(backend.local, "_command", command)
    view = SimpleNamespace(fresh_network=True)
    assert backend.OctopusMappedBackend._gateway_main(view, lane) == 112
    actual = backend.GatewayServices.argv(lane)
    with pytest.raises(UnknownOutcome):
        backend.OctopusMappedBackend._gateway_main(view, lane)


def test_backend_start_and_ready_gate_order():
    import ast

    source = ast.parse(Path(__file__).with_name("octopus_mapped_backend.py").read_text())
    backend = next(
        n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "OctopusMappedBackend"
    )
    for name in ("__call__", "resume"):
        method = next(n for n in backend.body if isinstance(n, ast.FunctionDef) and n.name == name)
        text = ast.unparse(method)
        assert text.index("network_guard(") < text.index("self.services(lane)")
        assert text.rindex("network_guard(") > text.index("self._verify(")


@pytest.mark.parametrize("observed", ["before", "after", "foreign"])
def test_v2_retirement_shrinks_only_exact_same_generation_set(fixture, monkeypatch, observed):

    from provision_accounts import Lane, read_document

    root, calls, add = fixture
    monkeypatch.setattr(m, "ROOT", root.parent / "legacy")
    r = add("survivor", 35000)
    plan = Plan.model_validate(read_document(r / "plan.json"))
    retired = Lane(
        plan.model_copy(
            update={
                "subject": "retired",
                "claim": "b" * 24,
                "storage_port": 36000,
                "gateway_port": 36001,
                "nats_port": 36002,
            }
        ),
        root / "retired",
    )
    before = "a" * 24 + ":35000:35001:35002," + "b" * 24 + ":36000:36001:36002"
    after = "a" * 24 + ":35000:35001:35002"
    state = {"rows": {"before": before, "after": after, "foreign": "unexpected"}[observed]}

    def run(argv, **kw):
        calls.append(argv[3:])
        assert argv[2] == m.FRESH_CONTROL
        action, site, rows = argv[3:]
        assert len(site) == 64
        if action == "set-local":
            assert state["rows"] == before and rows == after
            state["rows"] = rows
        return SimpleNamespace(returncode=int(rows != state["rows"]))

    monkeypatch.setattr(m.subprocess, "run", run)
    if observed == "foreign":
        with pytest.raises(UnknownOutcome):
            m.guard(root, fresh=True, retired=retired)
    else:
        m.guard(root, fresh=True, retired=retired)
        assert state["rows"] == after
    assert sum(c[0] == "set-local" for c in calls) == int(observed == "before")
