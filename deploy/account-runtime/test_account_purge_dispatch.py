"""Host dispatch contract; the destructive implementation is tested separately."""

import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import account_purge_dispatch as purge
    from managed_directory_client import ManagedDirectoryClient
finally:
    sys.path.pop(0)


@pytest.fixture
def host(tmp_path, monkeypatch):
    directory = Mock()
    directory.next_pending_purge.return_value = ("alice", "earslot_" + "a" * 24, 4)
    directory.purge_initialization.return_value = "ready"
    directory.finish_purge.return_value = True
    runtime = SimpleNamespace(
        smoke=SimpleNamespace(unknown=False), config=SimpleNamespace(module_extensions=None)
    )
    inventory = SimpleNamespace(materials_policy_file=None)
    mapped = SimpleNamespace(
        directory=directory,
        existing=None,
        reserved_subjects=frozenset,
        check_launches=Mock(),
        layout=SimpleNamespace(resource_root=tmp_path),
    )
    stop = Event()
    monkeypatch.setattr(purge, "_mapped_fingerprint", lambda inv, root: "pinned")

    def run(execute):
        return purge.dispatch(runtime, inventory, mapped, "pinned", stop, execute=execute)

    return run, directory, runtime, mapped, stop


def test_dispatch_needs_new_explicit_intent_and_positive_postcondition(host):
    run, directory, _, mapped, _ = host
    log = []
    ticket = directory.next_pending_purge.return_value

    def clear(target, guard, empty):
        assert target == ticket and empty == "ready"
        guard()
        log.append("verified-empty")

    assert run(clear) == "completed"
    assert log == ["verified-empty"] and mapped.check_launches.call_count >= 3
    directory.finish_purge.assert_called_once_with(
        "alice", physical=ticket[1], expected_revision=4, success=True
    )
    directory.next_pending_purge.return_value = None
    assert run(lambda *_: pytest.fail("no intent")) == "idle"


@pytest.mark.parametrize("failure", ["unknown-work", "static", "revision-changed", "adapter-error"])
def test_never_reports_completion_on_unproven_resources(host, failure):
    run, directory, runtime, mapped, _ = host
    if failure == "unknown-work":
        runtime.smoke.unknown = True
    if failure == "static":
        mapped.reserved_subjects = lambda: frozenset({"retained"})
    if failure == "revision-changed":
        directory.purge_initialization.side_effect = ["ready", None]

    def clear(target, guard, empty):
        if failure in {"unknown-work", "static"}:
            pytest.fail("must not touch resources")
        if failure == "adapter-error":
            raise OSError
        guard()

    assert run(clear) == "failed"
    assert directory.finish_purge.call_args.kwargs["success"] is False


def test_unknown_completion_is_not_retried_as_failure(host):
    run, directory, _, _, _ = host
    directory.finish_purge.side_effect = OSError
    with pytest.raises(OSError):
        run(lambda *_: None)
    assert (
        directory.finish_purge.call_count == 1
        and directory.finish_purge.call_args.kwargs["success"] is True
    )


def test_shutdown_preserves_pending_for_the_next_owner_session(host):
    run, directory, _, _, stop = host

    def interrupt(target, guard, empty):
        stop.set()
        guard()

    assert run(interrupt) == "stopped"
    directory.finish_purge.assert_not_called()


def test_authorized_purge_crosses_private_worker_without_subject_substitution(tmp_path):
    from ear_api.account_directory import AccountDirectory
    from ear_api.upstream import GatewayError

    root = tmp_path / "directory"
    root.mkdir(mode=0o700)
    path = root / "accounts.json"
    store = AccountDirectory(path)
    owner = store.bootstrap(subject="owner").credential
    target = store.create(owner, subject="target").credential
    peer = store.create(owner, subject="peer").credential
    authority = ManagedDirectoryClient(
        (sys.executable, "-I", "-B", str(HERE / "managed_directory_worker.py"), str(path))
    )
    assert authority.next_pending_purge() is None
    row = store.request_purge(
        owner, subject="target", expected_revision=1, confirm_subject="target"
    )
    assert authority.next_pending_purge() == ("target", "target", row.revision)
    assert authority.purge_initialization("target", "target", row.revision) == "uninitialized"
    assert authority.purge_initialization("target", "peer", row.revision) is None
    assert not authority.finish_purge(
        "target", physical="peer", expected_revision=row.revision, success=True
    )
    assert not authority.finish_purge(
        "target", physical="target", expected_revision=row.revision + 1, success=True
    )
    assert authority.finish_purge(
        "target", physical="target", expected_revision=row.revision, success=False
    )
    assert authority.next_pending_purge() is None
    with pytest.raises(GatewayError) as exc:
        store.authenticate(target)
    assert exc.value.status == 401 and store.authenticate(peer).subject == "peer"
    retried = store.request_purge(
        owner, subject="target", expected_revision=row.revision, confirm_subject="target"
    )
    assert retried.revision > row.revision
    assert authority.finish_purge(
        "target", physical="target", expected_revision=retried.revision, success=True
    )
    assert [
        account.purge_state for account in store.list_accounts(owner) if account.subject == "target"
    ] == ["completed"]
