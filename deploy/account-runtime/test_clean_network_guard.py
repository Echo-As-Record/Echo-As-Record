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


def test_other_installation_unchanged(fixture):
    root, calls, _ = fixture
    m.guard(root.parent / "not-clean", register=True)
    assert not calls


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
