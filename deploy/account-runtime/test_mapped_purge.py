"""Real account intent, real file identities; no Docker or production resources."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from ear_api.multiuser import MultiuserSettings

from modules.core.api.tests.test_managed_only_multiuser import fresh_env as fresh_env

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import mapped_lane_layout as layout
    import mapped_purge as purge
    from mapped_layout_client import MappedLayoutClient, MappedPurgeAdapter
finally:
    sys.path.pop(0)


CLAIM = "a" * 24
TOKEN = "M" * 43


def _file(path, raw=b"user data"):
    path.write_bytes(raw)
    path.chmod(0o600)
    return path


def _setup(env, *, full=True, remove=True, alias=False, pending=False):
    cfg = MultiuserSettings.model_validate(env.config)
    d = env.directory
    tok = d.create(env.admin, subject="alice").credential
    physical = d.reserve_slot() if alias else "alice"
    plan = SimpleNamespace(subject=physical, claim=CLAIM, binding_token=TOKEN, storage_port=18383)
    if full:
        if not alias:
            d.request_initialization(tok)
        r = layout.LaneRequest(version=1, subject=physical, claim=CLAIM)
        assert layout.run(cfg, "prepare", r) == "prepared"
        pub = layout.PublishRequest.model_validate(
            r.model_dump() | dict(storage_port=18383, binding_token=TOKEN, storage_token="Y" * 43)
        )
        assert layout.run(cfg, "publish", pub) == "ready"
        if alias:
            proof = hashlib.sha256(env.target(physical).read_bytes()).hexdigest()
            assert d.offer_slot(physical, proof) and d.claim_slot(tok, physical, proof)
    if not full and pending:
        assert d.request_initialization(tok) == "pending"
    rev = d.authenticate(tok).revision
    if remove:
        rev = d.request_purge(
            env.admin, subject="alice", confirm_subject="alice", expected_revision=rev
        ).revision

    class Transport:
        inventory = object()

        def check_view(self, inventory):
            assert inventory is self.inventory

        def _exchange(self, op, data):
            assert op == "purge" and TOKEN.encode() not in data
            status = purge.run(cfg, purge.Request.model_validate_json(data))
            return json.dumps({"status": status}).encode()

    return MappedPurgeAdapter(
        cast(MappedLayoutClient, Transport()), "alice", physical, rev
    ), SimpleNamespace(plan=plan)


def test_exact_purge_and_resume_after_partial_removal(fresh_env, monkeypatch):
    env = fresh_env
    adapter, lane = _setup(env)
    policy = env.config["account_module_settings_directory"]
    keep = [
        _file(policy / name)
        for name in (
            "global.json",
            "account-alice2.json",
            "manual.account-alice2.json",
            ".runtime-alice2-legacy_ear.lock",
        )
    ]
    owned = [
        _file(policy / name)
        for name in (
            "account-alice.json",
            "extensions.account-alice.json",
            "manual.account-alice.json",
            ".runtime-alice-legacy_ear.lock",
        )
    ]
    root = env.resources / "alice"
    _file(root / "spool/blobs/private-recording")
    with owned[-1].open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(RuntimeError):
            adapter.capture(lane)
    proof = adapter.capture(lane)
    assert list(proof) == ["digest"] and len(proof["digest"]) == 64
    assert adapter.capture(lane) == proof
    with pytest.raises(RuntimeError):
        adapter.remove(lane, {"digest": "f" * 64}, lambda: True)
    # Start removal, lose the reply after one unlink. No first-time ownership is
    # inferred on replay; only original pins that still exist may be removed.
    unlink = os.unlink

    def interrupted(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == "alice.json":
            raise OSError("lost ack")

    with monkeypatch.context() as m:
        m.setattr(purge.os, "unlink", interrupted)
        with pytest.raises(RuntimeError):
            adapter.remove(lane, proof, lambda: True)
    assert not env.target("alice").exists() and root.is_dir()
    adapter.remove(lane, proof, lambda: True)
    assert adapter.absent(lane, proof) and not root.exists()
    assert not any(p.exists() for p in owned) and all(p.read_bytes() == b"user data" for p in keep)
    retained = (policy / ".purge-alice.json").read_text()
    assert "private-recording" not in retained and TOKEN not in retained
    with pytest.raises(RuntimeError):
        replace(adapter, revision=adapter.revision + 1).absent(lane, proof)


@pytest.mark.parametrize("drift", ["hardlink", "symlink", "fifo", "claim", "bearer", "descriptor"])
def test_fails_closed_for_unknown_ownership(fresh_env, drift):
    adapter, lane = _setup(fresh_env)
    root = fresh_env.resources / "alice"
    outside = _file(fresh_env.resources / "outside")
    if drift == "hardlink":
        os.link(outside, root / "alias")
    elif drift == "symlink":
        (root / "alias").symlink_to(outside)
    elif drift == "fifo":
        os.mkfifo(root / "fifo")
    elif drift == "claim":
        lane.plan.claim = "b" * 24
    elif drift == "bearer":
        lane.plan.binding_token = "Z" * 43
    else:
        fresh_env.target("alice").unlink()
    with pytest.raises(RuntimeError):
        adapter.capture(lane)
    assert root.is_dir() and outside.read_bytes() == b"user data"


@pytest.mark.parametrize("pending", [False, True])
def test_no_plan_requires_intent_no_lane_and_durable_receipt(fresh_env, pending):
    env = fresh_env
    adapter, _ = _setup(env, full=False, pending=pending)
    logical = "alice"
    pref = _file(env.config["account_module_settings_directory"] / "account-alice.json")
    with pytest.raises(RuntimeError):
        adapter.uninitialized_absent(logical)
    env.target(logical).symlink_to(pref)
    with pytest.raises(RuntimeError):
        adapter.remove_uninitialized(logical, lambda: True)
    env.target(logical).unlink()
    adapter.remove_uninitialized(logical, lambda: True)
    assert adapter.uninitialized_absent(logical) and not pref.exists()
    _file(pref)
    with pytest.raises(RuntimeError):
        adapter.remove_uninitialized(logical, lambda: True)
    assert pref.exists()


def test_live_account_and_mismatched_alias_never_enter_purge(fresh_env):
    adapter, lane = _setup(fresh_env, remove=False)
    with pytest.raises(RuntimeError):
        adapter.capture(lane)
    alias = "earslot_" + "0" * 24
    lane.plan.subject = alias
    with pytest.raises(RuntimeError):
        replace(adapter, physical=alias).capture(lane)
    assert fresh_env.target("alice").is_file()


@pytest.mark.parametrize("wrong_binding", [False, True])
def test_alias_and_bound_material_inboxes(fresh_env, tmp_path, wrong_binding):
    from ear_materials import Inbox

    env = fresh_env
    modules, materials = tmp_path / "modules", tmp_path / "materials"
    for path in (modules, materials):
        path.mkdir(0o700)
    env.config.update(managed_modules_directory=modules, managed_materials_directory=materials)
    adapter, lane = _setup(env, alias=True)
    policy = env.config["account_module_settings_directory"]
    for owner in (adapter.logical, adapter.physical, "sibling"):
        root = materials / owner
        root.mkdir(0o700)
        (root / "inbox").mkdir(0o700)
        Inbox.initialize_bound(
            root / "inbox", "sibling" if wrong_binding and owner == adapter.physical else owner
        )
        _file(policy / ("account-" + owner + ".json"))
    if wrong_binding:
        with pytest.raises(RuntimeError):
            adapter.capture(lane)
    else:
        proof = adapter.capture(lane)
        adapter.remove(lane, proof, lambda: True)
        assert adapter.absent(lane, proof)
    for owner in (adapter.logical, adapter.physical):
        assert (materials / owner).exists() is wrong_binding
        assert (policy / ("account-" + owner + ".json")).exists() is wrong_binding
    assert (materials / "sibling/inbox/materials.sqlite3").exists()
    assert (policy / "account-sibling.json").exists()


def test_new_admin_revision_reuses_preflight_but_not_replaced_inode(fresh_env):
    env = fresh_env
    adapter, lane = _setup(env)
    path = _file(env.config["account_module_settings_directory"] / "account-alice.json")
    proof = adapter.capture(lane)
    d = env.directory
    assert d.finish_purge(
        "alice", physical="alice", expected_revision=adapter.revision, success=False
    )
    new = d.request_purge(
        env.admin, subject="alice", confirm_subject="alice", expected_revision=adapter.revision
    )
    renewed = replace(adapter, revision=new.revision)
    assert renewed.capture(lane) == proof
    with pytest.raises(RuntimeError):
        adapter.remove(lane, proof, lambda: True)
    other = _file(path.with_suffix(".new"))
    os.replace(other, path)
    with pytest.raises(RuntimeError):
        renewed.capture(lane)
    with pytest.raises(RuntimeError):
        renewed.remove(lane, proof, lambda: True)
    assert env.target("alice").exists() and path.exists()


def test_gateway_must_drain_before_capture(fresh_env):
    from ear_llm_gateway.journal import Journal

    env = fresh_env
    adapter, lane = _setup(env)
    folder = env.resources / "alice/gateway-journal"
    folder.mkdir(0o700)
    # sqlite DB lifetime lock plus its live WAL state. Capturing an ambiguous
    # running owner is refused; after confirmed stop no proof is recaptured.
    db = folder / "journal.sqlite3"
    gateway = Journal(str(db))
    try:
        with pytest.raises(RuntimeError):
            adapter.capture(lane)
        assert db.is_file()
    finally:
        gateway.close()
    proof = adapter.capture(lane)
    adapter.remove(lane, proof, lambda: True)
    assert not folder.exists() and adapter.absent(lane, proof)


def test_relocated_parent_is_not_erased_through_old_fd(tmp_path):
    root = tmp_path / "resources"
    alice, bob = root / "alice", root / "bob"
    root.mkdir(mode=0o700)
    alice.mkdir(mode=0o700)
    bob.mkdir(mode=0o700)
    _file(alice / "one", b"preserved")
    destination = bob / "relocated"
    assert alice.resolve() == tmp_path.resolve() / "resources/alice"
    assert destination.resolve() == tmp_path.resolve() / "resources/bob/relocated"
    with purge._directory(root, trusted_parents=True) as fd:
        scopes = [("resource", root, "alice", True)]
        original = purge._scan(scopes, {root: fd})

        @contextmanager
        def race():
            alice.rename(destination)
            alice.mkdir(mode=0o700)
            yield

        with pytest.raises(RuntimeError):
            purge._scan(scopes, {root: fd}, prior=original, guard=race)
    assert (destination / "one").read_bytes() == b"preserved"
    assert alice.is_dir()


def test_multi_batch_erasure_releases_global_guard(fresh_env):
    adapter, lane = _setup(fresh_env)
    folder = fresh_env.resources / "alice/spool/blobs"
    for i in range(800):
        _file(folder / f"fixture-{i}")
    proof = adapter.capture(lane)
    adapter.remove(lane, proof, lambda: None)
    assert adapter.absent(lane, proof)
