"""Managed account erasure admission. No host resources or destructive operations."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_api.multiuser import _RuntimeApps
from fastapi.testclient import TestClient

from .test_dynamic_accounts import C
from .test_dynamic_accounts import env as env
from .test_dynamic_accounts import terminals as terminals
from .test_managed_accounts_http import ACCOUNTS, ME, edit, fail, write_headers
from .test_multiuser import ORIGIN, auth


def test_no_purge_without_host_opt_in(env, monkeypatch):
    monkeypatch.delenv("EAR_API_ACCOUNT_PURGE", raising=False)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        assert "purge_enabled" not in web.get(ACCOUNTS, headers=auth(env.admin)).json()
        fail(edit(web, env.admin, C, "purge", 1, confirm_subject=C), 404, "not_found")


def test_purge_guards_old_tombstone_retry_and_host_only_completion(env, monkeypatch):
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    directory = env.directory
    issued = directory.create(env.admin, subject=C).credential.get_secret_value()
    with TestClient(env.app(), base_url=ORIGIN) as web:
        path = f"{ACCOUNTS}/{C}/purge"
        body = {"expected_revision": 1, "confirm_subject": C}
        fail(web.post(path, headers={"Origin": ORIGIN}, json=body), 401, "unauthenticated")
        fail(web.post(path, headers=write_headers(issued), json=body), 403, "admin_required")
        fail(web.post(path, headers=auth(env.admin), json=body), 403, "origin_required")
        fail(
            web.post(
                path, headers=auth(env.admin) | {"Origin": "https://foreign.invalid"}, json=body
            ),
            403,
            "cross_origin_denied",
        )
        for bad in (
            {"expected_revision": 1},
            {**body, "success": True},
            {**body, "physical": "other"},
        ):
            fail(web.post(path, headers=write_headers(env.admin), json=bad), 422, "invalid_input")
        fail(
            edit(web, env.admin, C, "purge", 1, confirm_subject="other"),
            422,
            "purge_confirmation_required",
        )
        fail(
            edit(web, env.admin, "preview-a", "purge", 1, confirm_subject="preview-a"),
            409,
            "account_purge_requires_host",
        )
        assert web.get(ME, headers=auth(issued)).status_code == 200
        tombstone = edit(web, env.admin, C, "remove", 1)
        assert tombstone.json() == {"subject": C, "state": "removed", "revision": 2, "role": "user"}
        assert not directory.pending_purges()
        fail(
            edit(web, env.admin, C, "purge", 1, confirm_subject=C), 409, "account_revision_conflict"
        )
        queued = edit(web, env.admin, C, "purge", 2, confirm_subject=C)
        assert queued.status_code == 202 and queued.json()["purge_state"] == "pending"
        assert directory.next_pending_purge() == (C, C, 3)
        assert directory.purge_initialization(C, C, 3) == "uninitialized"
        assert directory.purge_initialization(C, "preview-b", 3) is None
        assert edit(web, env.admin, C, "purge", 3, confirm_subject=C).json() == queued.json()
        assert not directory.finish_purge(
            C, physical="preview-a", expected_revision=3, success=True
        )
        assert directory.finish_purge(C, physical=C, expected_revision=3, success=False)
        assert not directory.pending_purges()
        listing = web.get(ACCOUNTS, headers=auth(env.admin)).json()
        assert (
            listing["purge_enabled"] is True and listing["accounts"][-1]["purge_state"] == "failed"
        )
        retried = edit(web, env.admin, C, "purge", 3, confirm_subject=C)
        assert retried.status_code == 202 and retried.json()["revision"] == 4
        assert not directory.finish_purge(C, physical=C, expected_revision=3, success=True)
        assert directory.finish_purge(C, physical=C, expected_revision=4, success=True)
        assert not directory.finish_purge(C, physical=C, expected_revision=4, success=False)
        assert directory.read_account(env.admin, subject=C).purge_state == "completed"
        assert edit(web, env.admin, C, "purge", 4, confirm_subject=C).status_code == 200
        fail(web.get(ME, headers=auth(issued)), 401, "unauthenticated")
        fail(
            web.post(ACCOUNTS, headers=write_headers(env.admin), json={"subject": C}),
            409,
            "account_subject_reserved",
        )
        old_entry = json.loads(directory._file.path.read_bytes())["accounts"][-1]
        assert set(old_entry) == {
            "subject",
            "state",
            "revision",
            "role",
            "issued",
            "initialization",
        }


def test_last_admin_and_other_admin_purge(env, monkeypatch):
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    directory = env.directory
    other = directory.create(env.admin, subject=C, role="admin").credential.get_secret_value()
    directory.set_role(other, subject="preview-b", role="user", expected_revision=1)
    with TestClient(env.app(), base_url=ORIGIN) as web:
        fail(edit(web, other, C, "purge", 1, confirm_subject=C), 409, "last_active_admin")
        directory.set_role(other, subject="preview-b", role="admin", expected_revision=2)
        assert edit(web, env.admin, C, "purge", 1, confirm_subject=C).status_code == 202
        fail(web.get(ME, headers=auth(other)), 401, "unauthenticated")
        assert web.get(ME, headers=auth(env.admin)).status_code == 200


def test_interrupted_revocation_never_schedules_unconfirmed_intent(env, monkeypatch):
    directory = env.directory
    user = directory.create(env.admin, subject=C).credential
    with monkeypatch.context() as patch:

        def fail_write(*args, **kwargs):
            raise OSError("synthetic sidecar write failure")

        patch.setattr(directory._purges, "write", fail_write)
        with pytest.raises(GatewayError):
            directory.request_purge(env.admin, subject=C, expected_revision=1, confirm_subject=C)
    reopened = AccountDirectory(directory._file.path)
    assert reopened.read_account(env.admin, subject=C).purge_state is None
    assert not reopened.pending_purges()
    with pytest.raises(GatewayError) as denied:
        reopened.authenticate(user)
    assert denied.value.status == 401
    reopened.request_purge(env.admin, subject=C, expected_revision=2, confirm_subject=C)
    assert reopened.next_pending_purge() == (C, C, 3)


def test_revocation_precedes_drain_of_already_admitted_personal_http_request(
    env, terminals, monkeypatch
):
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    directory = env.directory
    key = env.enroll(C, ready=True)
    env.publish(C, env.descriptor())
    entered, release = threading.Event(), threading.Event()
    original = _RuntimeApps.load

    def pause(self, subject, bearer):
        route = original(self, subject, bearer)
        if subject == C:
            entered.set()
            assert release.wait(10)
        return route

    monkeypatch.setattr(_RuntimeApps, "load", pause)
    authority = env.app()
    monkeypatch.delenv("EAR_API_ACCOUNT_PURGE")
    # Feature-disabled API of the same generation must still participate in draining.
    with (
        TestClient(authority, base_url=ORIGIN) as web,
        TestClient(env.app(), base_url=ORIGIN) as user_web,
        ThreadPoolExecutor(1) as pool,
    ):
        live = pool.submit(user_web.get, "/v1/session", headers=auth(key))
        try:
            assert entered.wait(10)
            assert edit(web, env.admin, C, "purge", 1, confirm_subject=C).status_code == 202
            assert not directory.pending_purges()
            with directory.purge_guard(C, C, 2) as valid:
                assert not valid
            assert not directory.finish_purge(C, physical=C, expected_revision=2, success=True)
            fail(web.get(ME, headers=auth(key)), 401, "unauthenticated")
        finally:
            release.set()
        assert live.result(10).status_code == 200
        assert directory.next_pending_purge() == (C, C, 2)
        assert directory.purge_initialization(C, C, 2) == "ready"


def test_bound_slot_identity_remains_reserved_after_confirmed_deletion(env):
    directory = env.directory
    user = directory.create(env.admin, subject=C).credential
    slot = directory.reserve_slot()
    assert slot is not None and directory.finish_initialization(slot, ready=True)
    assert directory.offer_slot(slot, "a" * 64) and directory.claim_slot(user, slot, "a" * 64)
    directory.request_purge(env.admin, subject=C, expected_revision=1, confirm_subject=C)
    assert directory.pending_purges() == ((C, slot, 2),)
    assert not directory.finish_purge(C, physical=C, expected_revision=2, success=True)
    assert directory.finish_purge(C, physical=slot, expected_revision=2, success=True)
    assert directory.slot_binding(C) == (slot, "a" * 64)
    assert directory.standby_slot() is None and directory.reserve_slot() != slot
