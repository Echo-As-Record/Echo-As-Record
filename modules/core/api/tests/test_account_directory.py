from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from typing import cast

import pytest
from ear_api import account_directory
from ear_api.account_directory import (
    AccountDirectory,
    AccountRecord,
    AccountRole,
    Bearer,
    IssuedAccount,
)
from ear_api.models import MAX_REVISION
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError


@pytest.fixture
def path(tmp_path: Path) -> Path:
    root = tmp_path / "identities"
    root.mkdir(mode=0o700)
    return root / "accounts.json"


@pytest.fixture
def seeded(path: Path) -> tuple[AccountDirectory, IssuedAccount]:
    directory = AccountDirectory(path)
    return directory, directory.bootstrap(subject="owner")


def fail[**P](
    status: int, code: str, action: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs
) -> GatewayError:
    with pytest.raises(GatewayError) as error:
        action(*args, **kwargs)
    assert (error.value.status, error.value.code, str(error.value)) == (status, code, code)
    return error.value


def test_bootstrap_create_read_and_auth_never_echo_credentials(
    path: Path, seeded: tuple[AccountDirectory, IssuedAccount], caplog: pytest.LogCaptureFixture
) -> None:
    directory, admin = seeded
    user = directory.create(admin.credential, subject="member-1")
    reopened = AccountDirectory(path)
    listed = reopened.list_accounts(admin.credential)
    read = reopened.read_account(admin.credential, subject="member-1")
    assert listed == (admin.account, user.account)
    assert read == user.account
    assert type(read) is AccountRecord
    assert read.model_dump() == {
        "subject": "member-1",
        "role": "user",
        "state": "active",
        "revision": 1,
    }
    assert admin.account.role == "admin"
    assert reopened.authenticate(user.credential.get_secret_value()) == read
    raw = path.read_text()
    marker = path.with_name(path.name + ".initialized")
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert {stat.S_IMODE(file.stat().st_mode) for file in (path, marker)} == {0o600}
    for issue in (admin, user):
        clear = issue.credential.get_secret_value()
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", clear)
        digest = hashlib.sha256(clear.encode("ascii")).hexdigest()
        assert digest in raw
        assert all(clear not in visible for visible in (raw, marker.read_text(), repr(issue)))
        assert all(digest not in visible for visible in (repr(listed), repr(read), repr(issue)))
        error = fail(422, "invalid_input", directory.create, admin.credential, subject=clear)
        assert clear not in repr(error)
        assert error.__context__ is None
        assert clear not in caplog.text
    fail(409, "account_directory_already_initialized", lambda: reopened.bootstrap(subject="other"))


def test_unauthorized_reads_and_every_write(path: Path, seeded) -> None:
    directory, admin = seeded
    user = directory.create(admin.credential, subject="member")
    original = path.read_bytes()
    for bearer, status, code in (
        (None, 401, "unauthenticated"),
        ("Bearer " + admin.credential.get_secret_value(), 401, "unauthenticated"),
        ("A" * 43, 401, "unauthenticated"),
        # Router snapshots are not credentials.
        (cast(Bearer, admin.account), 401, "unauthenticated"),
        (user.credential, 403, "admin_required"),
    ):
        fail(status, code, directory.list_accounts, bearer)
        fail(status, code, directory.read_account, bearer, subject="owner")
        fail(status, code, directory.create, bearer, subject="another", role="admin")
        for action in (directory.disable, directory.reenable_with_new_credential, directory.remove):
            fail(status, code, action, bearer, subject="owner", expected_revision=1)
        fail(
            status,
            code,
            directory.set_role,
            bearer,
            subject="owner",
            role="user",
            expected_revision=1,
        )
    assert path.read_bytes() == original


def test_roles_change_on_same_bearer_and_last_active_admin_cannot_be_removed(seeded) -> None:
    directory, admin = seeded
    bearer = admin.credential
    user = directory.create(bearer, subject="member")
    for action in (directory.disable, directory.remove):
        fail(409, "last_active_admin", action, bearer, subject="owner", expected_revision=1)
    fail(
        409,
        "last_active_admin",
        directory.set_role,
        bearer,
        subject="owner",
        role="user",
        expected_revision=1,
    )
    cached = directory.authenticate(bearer)
    promoted = directory.set_role(bearer, subject="member", role="admin", expected_revision=1)
    assert directory.authenticate(user.credential) == promoted
    demoted = directory.set_role(user.credential, subject="owner", role="user", expected_revision=1)
    assert (demoted.subject, demoted.role, demoted.revision) == ("owner", "user", 2)
    assert cached.role == "admin"
    assert directory.authenticate(bearer) == demoted
    fail(403, "admin_required", lambda: directory.create(bearer, subject="never"))
    granted = directory.set_role(
        user.credential, subject="owner", role="admin", expected_revision=2
    )
    assert directory.authenticate(bearer) == granted
    assert directory.disable(bearer, subject="member", expected_revision=2).state == "disabled"
    for action in (directory.disable, directory.remove):
        fail(409, "last_active_admin", action, bearer, subject="owner", expected_revision=3)
    fail(401, "unauthenticated", lambda: directory.create(user.credential, subject="no"))


def test_disable_reenable_tombstone_and_collision_with_retired_bearer(
    path: Path, seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, admin = seeded
    bearer = admin.credential
    user = directory.create(bearer, subject="member")
    old = user.credential
    disabled = directory.disable(bearer, subject="member", expected_revision=1)
    assert (disabled.state, disabled.revision) == ("disabled", 2)
    fail(401, "unauthenticated", lambda: AccountDirectory(path).authenticate(old))
    fail(409, "account_subject_reserved", lambda: directory.create(bearer, subject="member"))
    fail(
        409,
        "account_revision_conflict",
        lambda: directory.reenable_with_new_credential(
            bearer, subject="member", expected_revision=1
        ),
    )
    generate = account_directory.secrets.token_urlsafe
    with monkeypatch.context() as patch:
        patch.setattr(account_directory.secrets, "token_urlsafe", lambda _: old.get_secret_value())
        fail(
            503,
            "account_directory_unavailable",
            lambda: directory.reenable_with_new_credential(
                bearer, subject="member", expected_revision=2
            ),
        )
        assert directory.read_account(bearer, subject="member") == disabled
        attempts = iter((old.get_secret_value(), generate(32)))
        patch.setattr(account_directory.secrets, "token_urlsafe", lambda _: next(attempts))
        replacement = directory.reenable_with_new_credential(
            bearer, subject="member", expected_revision=2
        )
    assert replacement.credential != old
    assert (replacement.account.subject, replacement.account.revision) == ("member", 3)
    assert AccountDirectory(path).authenticate(replacement.credential) == replacement.account
    fail(401, "unauthenticated", lambda: directory.authenticate(old))
    tombstone = directory.remove(bearer, subject="member", expected_revision=3)
    assert (tombstone.state, tombstone.revision) == ("removed", 4)
    assert AccountDirectory(path).read_account(bearer, subject="member") == tombstone
    fail(401, "unauthenticated", lambda: directory.authenticate(replacement.credential))
    fail(409, "account_subject_reserved", lambda: directory.create(bearer, subject="member"))
    fail(
        409,
        "account_state_conflict",
        lambda: directory.reenable_with_new_credential(
            bearer, subject="member", expected_revision=4
        ),
    )


def test_strict_inputs_and_revisions(path: Path, seeded) -> None:
    directory, admin = seeded
    bearer = admin.credential
    user = directory.create(bearer, subject="member")
    original = path.read_bytes()
    for subject in ("", "-name", "AlicE", "name ", "name\n", "../name", "é", "a" * 33, 123):
        fail(422, "invalid_input", directory.create, bearer, subject=cast(str, subject))
    for bad in (True, "1", 1.0, None, 0, MAX_REVISION + 1):
        fail(
            422,
            "invalid_input",
            directory.disable,
            bearer,
            subject="member",
            expected_revision=cast(int, bad),
        )
    fail(
        422,
        "invalid_input",
        directory.create,
        bearer,
        subject="another",
        role=cast(AccountRole, "root"),
    )
    fail(404, "account_not_found", lambda: directory.read_account(bearer, subject="missing"))
    fail(
        409,
        "account_revision_conflict",
        lambda: directory.set_role(bearer, subject="member", role="user", expected_revision=2),
    )
    assert (
        directory.set_role(bearer, subject="member", role="user", expected_revision=1)
        == user.account
    )
    assert path.read_bytes() == original
    payload = json.loads(original)
    payload["accounts"][1]["revision"] = MAX_REVISION
    path.write_text(json.dumps(payload))
    fail(
        409,
        "account_revision_exhausted",
        lambda: directory.disable(bearer, subject="member", expected_revision=MAX_REVISION),
    )


def test_failed_atomic_replace_leaves_directory_unchanged(path: Path, seeded, monkeypatch) -> None:
    directory, admin = seeded
    user = directory.create(admin.credential, subject="member")
    before = path.read_bytes()

    def bad_replace(*args, **kwargs):
        raise OSError("synthetic path details not for callers")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", bad_replace)
        fail(
            503,
            "account_directory_unavailable",
            lambda: directory.disable(admin.credential, subject="member", expected_revision=1),
        )
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".ear-settings-*.tmp"))
    assert AccountDirectory(path).authenticate(user.credential) == user.account


def test_never_recreate_after_loss_and_no_implicit_bootstrap(path: Path) -> None:
    directory = AccountDirectory(path)
    fail(503, "account_directory_unavailable", lambda: directory.authenticate("x" * 43))
    assert not list(path.parent.iterdir())
    admin = directory.bootstrap(subject="owner")
    path.unlink()
    reopened = AccountDirectory(path)
    fail(503, "account_directory_unavailable", lambda: reopened.authenticate(admin.credential))
    fail(
        503,
        "account_directory_unavailable",
        lambda: reopened.create(admin.credential, subject="member"),
    )
    fail(409, "account_directory_already_initialized", lambda: reopened.bootstrap(subject="other"))
    assert not path.exists()


def test_interrupted_bootstrap_stays_closed(path: Path, monkeypatch) -> None:
    real_write = PrivateSettingsFile.write

    def interrupted(self: PrivateSettingsFile, directory: int, data: bytes) -> None:
        if self.path == path:
            raise OSError("synthetic failure after claim")
        real_write(self, directory, data)

    with monkeypatch.context() as patch:
        patch.setattr(PrivateSettingsFile, "write", interrupted)
        fail(
            503,
            "account_directory_unavailable",
            lambda: AccountDirectory(path).bootstrap(subject="owner"),
        )
    assert not path.exists()
    fail(
        503, "account_directory_unavailable", lambda: AccountDirectory(path).authenticate("x" * 43)
    )
    fail(
        409,
        "account_directory_already_initialized",
        lambda: AccountDirectory(path).bootstrap(subject="other"),
    )


def test_lost_marker_never_makes_existing_data_reinitializable(path: Path, seeded) -> None:
    directory, admin = seeded
    raw = path.read_bytes()
    path.with_name(path.name + ".initialized").unlink()
    fail(503, "account_directory_unavailable", lambda: directory.authenticate(admin.credential))
    fail(409, "account_directory_already_initialized", lambda: directory.bootstrap(subject="other"))
    assert path.read_bytes() == raw


@pytest.mark.parametrize("unsafe", ("directory_mode", "symlink", "hardlink", "file_mode", "parent"))
def test_private_path_checks(unsafe: str, path: Path, seeded) -> None:
    directory, admin = seeded
    if unsafe == "directory_mode":
        path.parent.chmod(0o755)
    elif unsafe == "symlink":
        other = path.with_name("other")
        path.rename(other)
        path.symlink_to(other)
    elif unsafe == "hardlink":
        path.with_name("other").hardlink_to(path)
    elif unsafe == "file_mode":
        path.chmod(0o640)
    else:
        path.parent.parent.chmod(0o777)
    fail(503, "account_directory_unavailable", lambda: directory.authenticate(admin.credential))


@pytest.mark.parametrize(
    "invalid", ("nonunique", "no_admin", "non_strict", "duplicate_keys", "token")
)
def test_corrupt_file_fails_closed_without_leaking(path: Path, seeded, invalid: str) -> None:
    directory, admin = seeded
    raw = path.read_bytes()
    payload = json.loads(raw)
    record = payload["accounts"][0]
    clear = admin.credential.get_secret_value()
    if invalid == "nonunique":
        payload["accounts"].append(record)
    elif invalid == "no_admin":
        record["state"] = "disabled"
    elif invalid == "non_strict":
        record["revision"] = True
    elif invalid == "token":
        record["issued"] = [clear]
    path.write_bytes(
        raw.replace(b'"version":1', b'"version":1,"version":1')
        if invalid == "duplicate_keys"
        else json.dumps(payload).encode()
    )
    error = fail(
        503, "account_directory_unavailable", lambda: directory.authenticate(admin.credential)
    )
    assert clear not in repr(error)
    assert error.__context__ is None


def test_cross_instance_cas_race(path: Path, seeded) -> None:
    directory, admin = seeded
    bearer = admin.credential
    user = directory.create(bearer, subject="member")
    gate = Barrier(2, timeout=5)

    def edit(disable: bool) -> AccountRecord | str:
        challenger = AccountDirectory(path)
        gate.wait()
        try:
            if disable:
                return challenger.disable(bearer, subject="member", expected_revision=1)
            return challenger.set_role(bearer, subject="member", role="admin", expected_revision=1)
        except GatewayError as exc:
            assert exc.status == 409
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as threads:
        outcome = list(threads.map(edit, (True, False)))
    assert outcome.count("account_revision_conflict") == 1
    (winner,) = (value for value in outcome if isinstance(value, AccountRecord))
    assert winner.revision == 2
    assert AccountDirectory(path).read_account(bearer, subject="member") == winner
    if winner.state == "active":
        assert directory.authenticate(user.credential).role == "admin"
    else:
        fail(401, "unauthenticated", lambda: directory.authenticate(user.credential))


def test_two_admins_cannot_both_disable_themselves(path: Path, seeded) -> None:
    directory, admin = seeded
    second = directory.create(admin.credential, subject="second", role="admin")
    gate = Barrier(2, timeout=5)

    def disable_self(issue: IssuedAccount) -> AccountRecord | str:
        challenger = AccountDirectory(path)
        gate.wait()
        try:
            return challenger.disable(
                issue.credential, subject=issue.account.subject, expected_revision=1
            )
        except GatewayError as exc:
            assert exc.status == 409
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as threads:
        first_result, second_result = threads.map(disable_self, (admin, second))
    assert (first_result == "last_active_admin") != (second_result == "last_active_admin")
    remaining = admin if first_result == "last_active_admin" else second
    accounts = directory.list_accounts(remaining.credential)
    assert sum(account.state == "active" and account.role == "admin" for account in accounts) == 1


def test_concurrent_bootstrap_issues_at_most_one_credential(path: Path) -> None:
    gate = Barrier(2, timeout=5)

    def initialize(subject: str) -> IssuedAccount | str:
        challenger = AccountDirectory(path)
        gate.wait()
        try:
            return challenger.bootstrap(subject=subject)
        except GatewayError as exc:
            assert exc.status == 409
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as threads:
        outcome = list(threads.map(initialize, ("first", "second")))
    assert outcome.count("account_directory_already_initialized") == 1
    (winner,) = (value for value in outcome if isinstance(value, IssuedAccount))
    assert AccountDirectory(path).list_accounts(winner.credential) == (winner.account,)


def test_queued_write_rechecks_admin_after_lock_acquisition(
    path: Path, seeded, monkeypatch
) -> None:
    directory, first = seeded
    second = directory.create(first.credential, subject="second", role="admin")
    entered_replace = Event()
    allow_replace = Event()
    queued_for_lock = Event()
    real_replace = os.replace
    real_flock = account_directory.PrivateSettingsFile.locked

    def paused_replace(*args, **kwargs):
        entered_replace.set()
        assert allow_replace.wait(5)
        real_replace(*args, **kwargs)

    contender = AccountDirectory(path)

    def observe_lock(self: PrivateSettingsFile, *, write: bool):
        if self is contender._file:
            assert write
            queued_for_lock.set()
        return real_flock(self, write=write)

    with ThreadPoolExecutor(max_workers=2) as threads, monkeypatch.context() as patch:
        patch.setattr(os, "replace", paused_replace)
        patch.setattr(PrivateSettingsFile, "locked", observe_lock)
        demoting = threads.submit(
            directory.set_role, first.credential, subject="second", role="user", expected_revision=1
        )
        assert entered_replace.wait(5)
        queued = threads.submit(contender.create, second.credential, subject="must-not-exist")
        try:
            assert queued_for_lock.wait(5)
        finally:
            allow_replace.set()
        assert demoting.result(timeout=5).role == "user"
        fail(403, "admin_required", queued.result, timeout=5)
    assert directory.list_accounts(first.credential)[-1].subject == "second"


def test_directory_fsync_failure_is_not_reported_as_rollback(
    path: Path, seeded, monkeypatch
) -> None:
    directory, admin = seeded
    user = directory.create(admin.credential, subject="member")
    real_fsync = os.fsync

    def uncertain(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("synthetic durability error after rename")
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", uncertain)
        fail(
            503,
            "account_directory_unavailable",
            directory.disable,
            admin.credential,
            subject="member",
            expected_revision=1,
        )
    # The rename may have landed; clients must reread and must not blindly retry.
    latest = AccountDirectory(path).read_account(admin.credential, subject="member")
    assert (latest.state, latest.revision) == ("disabled", 2)
    fail(401, "unauthenticated", directory.authenticate, user.credential)
    fail(
        409,
        "account_revision_conflict",
        directory.disable,
        admin.credential,
        subject="member",
        expected_revision=1,
    )


def test_capacity_reserves_space_for_revocation(seeded, monkeypatch) -> None:
    directory, admin = seeded
    bearer = admin.credential
    directory.create(bearer, subject="member")
    # Set the byte budget to exactly two admitted entries' worst lifecycle shape.
    with directory._file.locked(write=False) as fd:
        state = directory._read(fd)
    worst = state.model_copy(
        update={
            "accounts": [
                a.model_copy(
                    update={
                        "role": "admin",
                        "state": "disabled",
                        "initialization": "uninitialized",
                        "revision": account_directory.MAX_REVISION,
                    }
                )
                for a in state.accounts
            ]
        }
    )
    monkeypatch.setattr(account_directory, "_LIMIT", len(worst.model_dump_json()) + 1)
    fail(409, "account_directory_capacity", directory.create, bearer, subject="extra")
    assert directory.disable(bearer, subject="member", expected_revision=1).state == "disabled"
    fail(
        409,
        "account_directory_capacity",
        directory.reenable_with_new_credential,
        bearer,
        subject="member",
        expected_revision=2,
    )
    assert directory.remove(bearer, subject="member", expected_revision=2).state == "removed"
    pending = directory.request_purge(
        bearer, subject="member", confirm_subject="member", expected_revision=3
    )
    assert pending.purge_state == "pending"
    assert directory.finish_purge("member", physical="member", expected_revision=4, success=True)
    assert directory.read_account(bearer, subject="member").purge_state == "completed"
