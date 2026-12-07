"""The private full-service reserve is neither an account nor a dispatch grant."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from ear_api import account_directory as directory
from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_api.directory_probe import probe_listing, probe_status

PROOF = "1" * 64


@pytest.fixture
def seeded(tmp_path):
    path = tmp_path / "accounts.json"
    store = AccountDirectory(path)
    admin = store.bootstrap(subject="admin").credential
    alpha = store.create(admin, subject="alpha").credential
    beta = store.create(admin, subject="beta").credential
    return path, store, admin, alpha, beta


def prepared(store):
    physical = store.reserve_slot()
    assert not store.offer_slot(physical, PROOF)
    assert store.finish_initialization(physical, ready=True)
    assert store.offer_slot(physical, PROOF)
    return physical


def test_no_account_until_click_never_dispatch_unclaimed(seeded):
    path, store, admin, alpha, _ = seeded
    old = path.read_bytes()
    assert b'"slots"' not in old
    assert store.slot_offer(alpha) is None
    assert path.read_bytes() == old
    physical = store.reserve_slot()
    assert store.reserve_slot() == physical
    assert store.pending_initializations() == (physical,)
    assert store.standby_slot() == (physical, "building")
    assert store.logical_subject(physical) is None
    assert store.slot_bindings() == {}
    assert store.slot_binding("alpha") is None
    assert store.physical_subject("alpha") == "alpha"
    assert physical not in [r.subject for r in store.list_accounts(admin)]
    assert physical not in [r[0] for r in store.runtime_snapshot() if r[2] == "ready"]
    assert "issued" not in json.loads(path.read_bytes())["slots"][0]
    for op in [lambda: store.authenticate(physical), lambda: store.authenticate(PROOF)]:
        with pytest.raises(GatewayError) as err:
            op()
        assert err.value.status == 401
    with pytest.raises(GatewayError) as err:
        store.create(admin, subject=physical)
    assert err.value.status == 409
    for action in [
        lambda: store.physical_subject(physical),
        lambda: store.read_account(admin, subject=physical),
        lambda: store.disable(admin, subject=physical, expected_revision=1),
        lambda: store.remove(admin, subject=physical, expected_revision=1),
        lambda: store.set_role(admin, subject=physical, role="admin", expected_revision=1),
    ]:
        with pytest.raises(GatewayError) as err:
            action()
        assert err.value.status == 404
    assert store.finish_initialization(physical, ready=True)
    assert store.standby_slot() == (physical, "prepared")
    assert store.slot_offer(alpha) is None
    assert not store.claim_slot(alpha, physical, PROOF)
    assert probe_status(path, physical)["result"] == ["active", "ready"]
    assert all(row[0] != physical for row in probe_listing(path, "snapshot")["result"])
    assert store.pending_initializations() == ()
    with store.runtime_admission(physical) as allowed:
        assert not allowed


def test_single_assignment_preserves_all_lifecycle_fences(seeded):
    path, store, admin, alpha, beta = seeded
    physical = prepared(store)
    assert store.slot_offer(alpha) == (physical, PROOF)
    assert not store.claim_slot(alpha, physical, "2" * 64)
    assert not store.claim_slot(alpha, "alpha", PROOF)
    assert store.claim_slot(alpha, physical, PROOF)
    assert not store.claim_slot(beta, physical, PROOF)
    assert store.slot_binding("alpha") == (physical, PROOF)
    assert store.physical_subject("alpha") == physical
    assert store.slot_bindings() == {physical: "alpha"}
    assert store.logical_subject(physical) == "alpha"
    assert store.initialization(alpha) == "ready"
    assert not store.offer_slot(physical, PROOF) and not store.withdraw_slot_offer(physical)
    assert store.standby_slot() is None
    assert store.authenticate(alpha).subject == "alpha"
    assert store.authenticate(alpha).revision == 1
    assert {s for s, _, _ in store.runtime_snapshot()} == {"admin", physical, "beta"}
    assert store.physical_subject("beta") == "beta"
    with store.runtime_admission(physical) as allowed:
        assert allowed
    with store.runtime_admission("alpha") as allowed:
        assert not allowed
    store.disable(admin, subject="alpha", expected_revision=1)
    with store.runtime_admission(physical) as allowed:
        assert not allowed
    with pytest.raises(GatewayError):
        store.slot_offer(alpha)
    new = store.reenable_with_new_credential(admin, subject="alpha", expected_revision=2).credential
    with pytest.raises(GatewayError):
        store.authenticate(alpha)
    assert store.initialization(new) == "ready"
    assert store.slot_binding("alpha") == (physical, PROOF)
    assert store.set_role(admin, subject="alpha", role="admin", expected_revision=3).role == "admin"
    store.remove(admin, subject="alpha", expected_revision=4)
    assert probe_status(path, physical)["result"] == ["removed", "ready"]
    with store.runtime_admission(physical) as allowed:
        assert not allowed
    assert AccountDirectory(path).slot_bindings() == {physical: "alpha"}
    assert store.reserve_slot() != physical and not store.claim_slot(beta, physical, PROOF)


def test_one_of_two_concurrent_claims_and_no_fallback_for_pending(seeded):
    path, store, _, alpha, beta = seeded
    physical = prepared(store)
    gate = Barrier(2)

    def claim(key):
        s = AccountDirectory(path)
        assert s.slot_offer(key) == (physical, PROOF)
        gate.wait(5)
        return s.claim_slot(key, physical, PROOF)

    with ThreadPoolExecutor(2) as group:
        flags = list(group.map(claim, (alpha, beta)))
    assert sorted(flags) == [False, True]
    winner, loser = (alpha, beta) if flags[0] else (beta, alpha)
    assert (
        store.initialization(winner) == "ready" and store.initialization(loser) == "uninitialized"
    )
    newer = store.reserve_slot()
    assert newer is not None
    assert store.request_initialization(loser) == "pending"  # explicit legacy cold mode
    assert store.reserve_slot() == newer  # idempotent existing reserve, no new allocation
    assert store.finish_initialization(newer, ready=True)
    assert store.offer_slot(newer, PROOF)
    assert not store.claim_slot(loser, newer, PROOF)
    assert store.finish_initialization(store.authenticate(loser).subject, ready=True)
    assert store.slot_binding(store.authenticate(loser).subject) is None


def test_invalidated_and_stale_offers_cannot_assign(seeded, monkeypatch):
    _, store, _, alpha, _ = seeded
    boot = "0" * 8 + "-" + "0" * 4 + "-" + "0" * 4 + "-" + "0" * 4 + "-" + "0" * 12
    clock = [1]
    monkeypatch.setattr(directory, "_clock", lambda: (boot, clock[0]))
    physical = prepared(store)
    assert store.slot_offer(alpha) == (physical, PROOF)
    assert store.withdraw_slot_offer(physical)
    assert not store.claim_slot(alpha, physical, PROOF)
    for ttl in (True, 0, 301):
        with pytest.raises(GatewayError):
            store.offer_slot(physical, PROOF, ttl_seconds=ttl)
    assert store.offer_slot(physical, PROOF, ttl_seconds=1)
    clock[0] += 10**9
    assert store.slot_offer(alpha) is None and not store.claim_slot(alpha, physical, PROOF)
    assert store.offer_slot(physical, PROOF, ttl_seconds=1)
    monkeypatch.setattr(directory, "_clock", lambda: ("1" + boot[1:], 1))
    assert store.slot_offer(alpha) is None
    assert not store.claim_slot(alpha, physical, PROOF)


def test_partial_and_corrupt_stores_never_reassign(seeded):
    path, store, admin, _, _ = seeded
    physical = store.reserve_slot()
    assert store.finish_initialization(physical, ready=False)
    assert store.reserve_slot() == physical and store.standby_slot() == (physical, "blocked")
    assert not store.finish_initialization(physical, ready=True)
    assert not store.offer_slot(physical, PROOF)
    state = json.loads(path.read_bytes())
    state["slots"][0]["owner"] = "beta"
    path.write_text(json.dumps(state))
    with pytest.raises(GatewayError) as err:
        store.list_accounts(admin)
    assert err.value.status == 503


def test_legacy_name_collision_does_not_hide_or_adopt_an_existing_account(seeded, monkeypatch):
    path, store, admin, _, _ = seeded
    # Represents a legacy principal from an earlier version (before namespace reservation).
    state = json.loads(path.read_bytes())
    old_name = "earslot_" + "a" * 24
    state["accounts"][1]["subject"] = old_name
    path.write_text(json.dumps(state))
    assert store.physical_subject(old_name) == old_name
    assert store.read_account(admin, subject=old_name).subject == old_name
    monkeypatch.setattr(directory.secrets, "token_hex", lambda _: "a" * 24)
    with pytest.raises(GatewayError):
        store.reserve_slot()
    assert store.standby_slot() is None


def test_claim_reply_lost_is_not_permission_to_reuse_or_rebind(seeded, monkeypatch):
    path, store, _, alpha, beta = seeded
    physical = prepared(store)
    write = store._file.write

    def lost(fd, data):
        write(fd, data)
        raise OSError("lost reply after write")

    with monkeypatch.context() as local:
        local.setattr(store._file, "write", lost)
        with pytest.raises(GatewayError):
            store.claim_slot(alpha, physical, PROOF)
    reopened = AccountDirectory(path)
    assert reopened.initialization(alpha) == "ready"
    assert reopened.slot_binding("alpha") == (physical, PROOF)
    assert not reopened.claim_slot(beta, physical, PROOF)
    assert reopened.reserve_slot() != physical


def test_disable_after_reading_verified_offer_prevents_late_claim(seeded):
    _, store, admin, alpha, beta = seeded
    physical = prepared(store)
    assert store.slot_offer(alpha) == (physical, PROOF)
    store.disable(admin, subject="alpha", expected_revision=1)
    with pytest.raises(GatewayError) as err:
        store.claim_slot(alpha, physical, PROOF)
    assert err.value.status == 401
    assert store.logical_subject(physical) is None
    assert store.claim_slot(beta, physical, PROOF)
    new = store.reenable_with_new_credential(admin, subject="alpha", expected_revision=2).credential
    assert store.initialization(new) == "uninitialized"
    assert not store.claim_slot(new, physical, PROOF)


def test_boot_id_from_host_works_without_reading_host_proc_in_helper(seeded, monkeypatch):
    _, store, _, alpha, _ = seeded
    boot, _ = directory._clock()
    physical = store.reserve_slot()
    assert store.finish_initialization(physical, ready=True)
    with monkeypatch.context() as local:

        def unavailable():
            raise AssertionError("worker must not open a host-only proc path")

        local.setattr(directory, "_clock", unavailable)
        assert store.offer_slot(physical, PROOF, ttl_seconds=180, boot_id=boot)
    assert store.claim_slot(alpha, physical, PROOF)


def test_reserve_cannot_consume_last_logical_identity(seeded):
    _, store, admin, _, _ = seeded
    for index in range(directory._MAX_ACCOUNTS - 4):
        store.create(admin, subject=f"user{index}")
    physical = store.reserve_slot()
    last = store.create(admin, subject="last").credential
    assert len(store.list_accounts(admin)) == directory._MAX_ACCOUNTS
    assert len(store.runtime_snapshot()) == directory._MAX_ACCOUNTS + 1  # private rows only
    with pytest.raises(GatewayError) as err:
        store.create(admin, subject="overflow")
    assert err.value.status == 409
    with pytest.raises(GatewayError) as err:
        store.request_initialization(last, wait_for_standby=True)
    assert (err.value.status, err.value.code) == (503, "standby_slot_unavailable")
    assert store.standby_slot() == (physical, "building")
    assert store.initialization(last) == "uninitialized"
    assert store.pending_initializations() == (physical,)
    assert store.finish_initialization(physical, ready=True)
    assert store.offer_slot(physical, PROOF)
    assert store.claim_slot(last, physical, PROOF)
    # An API fallback racing the successful claim reads the current state unchanged.
    assert store.request_initialization(last, wait_for_standby=True) == "ready"
    assert len(store.runtime_snapshot()) == directory._MAX_ACCOUNTS
    assert store.reserve_slot() != physical  # capped logins do not preclude the next reserve


def test_missed_offer_does_not_enqueue_a_second_lane_and_can_be_retried(seeded, monkeypatch):
    path, store, _, alpha, beta = seeded
    boot, now = directory._clock()
    clock = [now]
    monkeypatch.setattr(directory, "_clock", lambda: (boot, clock[0]))
    slot = prepared(store)
    clock[0] += 60 * 10**9
    assert store.slot_offer(alpha) is None
    before = path.read_bytes()
    with pytest.raises(GatewayError) as err:
        store.request_initialization(alpha, wait_for_standby=True)
    assert (err.value.status, err.value.code) == (503, "standby_slot_unavailable")
    assert path.read_bytes() == before and store.pending_initializations() == ()
    assert store.offer_slot(slot, PROOF)
    assert store.claim_slot(alpha, slot, PROOF)
    # No unclaimed slot exists now: unrestricted fallback follows normal cold path.
    assert store.request_initialization(beta, wait_for_standby=True) == "pending"
    assert store.request_initialization(beta, wait_for_standby=True) == "pending"


def test_blocked_empty_lane_never_strands_new_caller_and_default_is_unchanged(seeded):
    _, store, _, alpha, beta = seeded
    slot = store.reserve_slot()
    assert store.finish_initialization(slot, ready=False)
    with pytest.raises(GatewayError) as err:
        store.request_initialization(alpha, wait_for_standby=True)
    assert (err.value.status, err.value.code) == (503, "standby_slot_unavailable")
    assert store.initialization(alpha) == "uninitialized"
    assert store.request_initialization(beta) == "pending"


def test_real_pending_after_idle_scan_wins_reservation_race(seeded):
    path, _, _, alpha, _ = seeded
    host, api = AccountDirectory(path), AccountDirectory(path)
    assert host.pending_initializations() == () and host.standby_slot() is None
    assert api.request_initialization(alpha, wait_for_standby=True) == "pending"
    queued = path.read_bytes()
    assert host.reserve_slot() is None
    assert path.read_bytes() == queued  # no slot, new credential or write from the losing host
    assert host.pending_initializations() == ("alpha",) and host.standby_slot() is None
    assert host.finish_initialization("alpha", ready=True)
    assert host.reserve_slot() is not None  # replenish only once the signup left the queue
