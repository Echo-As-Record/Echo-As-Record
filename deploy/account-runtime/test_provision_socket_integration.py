"""Provisioner wiring into the stock Linux lane; synthetic dependencies only."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from ear_api.account_directory import AccountDirectory
from ear_contracts import SemanticRecord, new_id

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    from test_provision_accounts import config, local, provision
    from test_provision_lane_socket import (
        _API,
        _OTHER,
        _WRITER,
        _access_acl,
        _identity,
        _process,
        _wait_gateway,
    )
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux socket provisioning")
_SUBJECT = "alpha"


@pytest.fixture
def layout():
    with TemporaryDirectory(prefix="ear-c32-", dir="/dev/shm") as temporary:
        base = Path(temporary)
        base.chmod(0o711)
        root = base / "shared"
        root.mkdir(mode=0o700)
        uid = int(os.environ.get("EAR_LANE_SOCKET_TEST_SUBUID", "4242"))
        os.setxattr(root, "system.posix_acl_access", _access_acl(7, 1, uid))
        original = config(base).inventory
        inv = provision.HostInventory.model_validate(
            original.model_dump() | {"storage_socket_root": root, "api_host_uid": uid}
        )
        yield original, inv


def _lane(inv):
    resources = inv.managed_runtime_resources_directory
    root = provision.child_directory(resources, _SUBJECT)
    return provision.Lane(provision._plan(root / "plan.json", _SUBJECT, inv), root)


def test_inventory_binding_is_opt_in_and_disjoint(layout):
    old, inv = layout
    raw = old.model_dump()
    assert "storage_socket_root" not in raw and "api_host_uid" not in raw
    assert (
        provision.HostInventory.model_validate(
            raw | {"storage_socket_root": None, "api_host_uid": None}
        ).fingerprint()
        == old.fingerprint()
        != inv.fingerprint()
    )
    for changes in (
        {"storage_socket_root": None},
        {"api_host_uid": None},
        {"api_host_uid": os.geteuid()},
        {"api_host_uid": str(inv.api_host_uid)},
        {"api_host_uid": True},
        {"storage_socket_root": str(inv.storage_socket_root) + "/"},
    ):
        with pytest.raises(ValueError):
            provision.HostInventory.model_validate(inv.model_dump() | changes)
    inv.check_paths()
    root = inv.policy_root / "shared"
    inv.storage_socket_root.rename(root)
    with pytest.raises(ValueError, match="disjoint"):
        provision.HostInventory.model_validate(
            inv.model_dump() | {"storage_socket_root": root}
        ).check_paths()


def test_unclaimed_socket_and_unexpected_spec_fail_before_services(layout, monkeypatch):
    old, inv = layout
    target = Mock()
    monkeypatch.setattr(local, "_broker_target", target)
    lane = _lane(inv)
    path = inv.storage_socket_root / f"{_SUBJECT}.sock"
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(path))
    inode = path.stat().st_ino
    with pytest.raises(provision.UnknownOutcome, match="unsafe Storage socket binding"):
        local.LocalLaneBackend(inv)(lane, lambda: None)
    assert path.stat().st_ino == inode
    spec_file = lane.root / "storage-socket.json"
    assert not spec_file.exists()
    provision.write_document(spec_file, {"version": 1})
    with pytest.raises(provision.UnknownOutcome, match="unexpected Storage socket spec"):
        local.LocalLaneBackend(old)(_lane(inv), lambda: None)
    with pytest.raises(provision.UnknownOutcome, match="unsafe Storage socket binding"):
        local.LocalLaneBackend(inv).resume(lane, lambda: None)
    assert path.stat().st_ino == inode
    target.assert_not_called()


def _mapped_identity(lane, shared, uid, *, inside_uid=4242, token=_API):
    """A real non-root peer in a separate user/mount namespace, no daemon or network."""
    gid = os.environ.get("EAR_LANE_SOCKET_TEST_SUBGID", str(uid))
    with TemporaryDirectory(prefix="ear-c32-mount-", dir="/dev/shm") as temporary:
        mount = Path(temporary)
        return subprocess.run(
            [
                "/usr/bin/unshare",
                "--map-root-user",
                f"--map-users=4242:{uid}:2",
                f"--map-groups=4242:{gid}:2",
                "--mount",
                "--propagation",
                "private",
                "/bin/sh",
                "-ec",
                """mount --bind "$1" "$2"
                mount -o remount,bind,ro "$2"
                test "$(stat -c '%u' "$2/$3")" = 0
                case "$(findmnt -n -o VFS-OPTIONS --mountpoint "$2")" in
                    ro|ro,*) ;; *) exit 99;;
                esac
                exec /usr/bin/setpriv --reuid "$4" --regid "$4" --clear-groups \
                    /usr/bin/curl --unix-socket "$2/$3" --noproxy '*' --max-time 2 \
                    --silent --write-out '\\n%{http_code}' --header "$5" "$6"
                """,
                "sh",
                str(shared),
                str(mount),
                f"{_SUBJECT}.sock",
                str(inside_uid),
                f"Authorization: Bearer {token}",
                lane.plan.storage_url + "/v1/identity",
            ],
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=5,
            capture_output=True,
            text=True,
        )


@pytest.mark.parametrize(
    "failure", [None, "other PID", "socket ACL", "spec UID", "late spec UID", "rootless"]
)
def test_real_reconcile_wires_socket_before_start_and_checks_it_before_ready(
    layout, monkeypatch, failure
):
    if failure == "rootless" and "EAR_LANE_SOCKET_TEST_SUBUID" not in os.environ:
        pytest.skip(
            "set EAR_LANE_SOCKET_TEST_SUBUID and (if different) EAR_LANE_SOCKET_TEST_SUBGID"
        )
    _, inv = layout
    cfg = provision.HostConfig(enabled=True, inventory=inv)
    directory = AccountDirectory(inv.account_directory_file)
    owner = directory.bootstrap(subject="operator").credential
    credential = directory.create(owner, subject=_SUBJECT).credential
    assert directory.request_initialization(credential) == "pending"
    root, uid = inv.storage_socket_root, inv.api_host_uid
    spec_path = inv.managed_runtime_resources_directory / _SUBJECT / "storage-socket.json"
    expected = {"version": 1, "directory": str(root), "peer_uid": uid, "storage_loopback": True}
    path = root / f"{_SUBJECT}.sock"
    state = SimpleNamespace(lane=None, process=None)
    entries = {
        "api_user": {"token": _API},
        "recording": {"token": "r" * 43, "id": new_id()},
        "llm_gateway": {"token": _WRITER},
        "extraction": {"token": "e" * 43},
    }
    monkeypatch.setattr(local, "_broker_target", lambda mode: SimpleNamespace(mode=mode))
    monkeypatch.setattr(local, "_broker", Mock())
    database = Mock(return_value="synthetic")
    monkeypatch.setattr(local, "_database", database)
    rule_id = new_id()

    def identity_files(_dsn, lane, _check, *, resume=False):
        if not resume:
            identities = provision.child_directory(lane.root, "identities")
            for name in ("recording", "llm_gateway"):
                provision.write_document(identities / f"{name}.json", entries[name])
        return entries

    def notes_rule(_dsn, lane, _token, _check):
        provision.write_document(lane.root / "managed-notes-rule.json", {"rule_id": rule_id})
        return rule_id

    monkeypatch.setattr(local, "_identities", identity_files)
    monkeypatch.setattr(local, "_notes_rule", notes_rule)
    register = MagicMock()
    if failure == "late spec UID":

        def tamper_after_registration(*_args):
            spec_path.write_text(json.dumps(expected | {"peer_uid": uid + 1}))

        register.return_value.__enter__.return_value.subscribe.side_effect = (
            tamper_after_registration
        )
    monkeypatch.setattr(local, "RemoteStorageClient", register)

    def stock_http(lane, _entries, check):
        check()
        _wait_gateway(state.process, lane.plan)
        assert _identity(lane.plan.storage_url, _API).status_code == 200
        if failure == "socket ACL":
            os.chmod(path, 0o600)
        if failure == "spec UID":
            spec_path.write_text(json.dumps(expected | {"peer_uid": uid + 1}))

    monkeypatch.setattr(local.LocalLaneBackend, "_verify_http", staticmethod(stock_http))

    class Service(local.SystemdServices):
        def __call__(self, lane):
            assert provision.read_document(spec_path) == expected
            assert stat.S_IMODE(spec_path.stat().st_mode) == 0o600
            assert state.lane is None or state.lane == lane
            state.lane = lane
            state.process = service_stack.enter_context(_process(lane.root))

    services = Service()

    def command(argv, **_kwargs):
        assert argv == [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--property=MainPID",
            services.unit(state.lane),
        ]
        pid = state.process.pid + (failure == "other PID")
        return SimpleNamespace(returncode=0, stdout=f"MainPID={pid}\n")

    monkeypatch.setattr(local, "_command", command)
    backend = local.LocalLaneBackend(inv, services=services)
    with ExitStack() as service_stack:
        on = failure in {None, "rootless"}
        result = provision.reconcile_once(cfg, directory, backend)
        assert result == {_SUBJECT: "ready" if on else "unknown"}
        assert directory.runtime_status(_SUBJECT) == ("active", "ready" if on else "pending")
        dto = provision.read_document(inv.managed_runtime_directory / f"{_SUBJECT}.json")
        if not on:
            assert dto is None
            if failure == "late spec UID":
                register.assert_called_once()
            else:
                register.assert_not_called()
            return
        assert dto["account"]["storage_url"] == state.lane.plan.storage_url
        assert str(root) not in json.dumps(dto)
        assert stat.S_IMODE(path.stat().st_mode) == 0o620
        register.assert_called_once()
        if failure == "rootless":
            connected = _mapped_identity(state.lane, root, uid)
            assert (
                connected.returncode == 0
                and connected.stdout == '{"codec":1,"module":"api_user"}\n200'
            ), connected.stderr
            missing_auth = _mapped_identity(state.lane, root, uid, token=_OTHER)
            assert missing_auth.returncode == 0 and missing_auth.stdout.endswith("\n401")
            denied = _mapped_identity(state.lane, root, uid, inside_uid=4243)
            assert denied.returncode == 7 and denied.stdout == "\n000"
            # Even if a fixture grants filesystem access, Storage itself must
            # reject the wrong kernel UID before a valid bearer reaches HTTP.
            attribute = "system.posix_acl_access"
            try:
                os.setxattr(root, attribute, _access_acl(7, 1, uid, uid + 1))
                os.setxattr(path, attribute, _access_acl(6, 2, uid, uid + 1))
                rejected = _mapped_identity(state.lane, root, uid, inside_uid=4243)
                assert rejected.returncode in (52, 56) and rejected.stdout == "\n000"
            finally:
                os.setxattr(root, attribute, _access_acl(7, 1, uid))
                os.setxattr(path, attribute, _access_acl(6, 2, uid))
        service_stack.close()
        assert not path.exists()
        _resume_prerequisites(monkeypatch, state.lane, entries, rule_id)
        inode = spec_path.stat().st_ino
        assert backend.resume(state.lane, lambda: None).storage_token == _API
        assert spec_path.stat().st_ino == inode and path.exists()
        register.assert_called_once()  # Resume only verifies the pinned consumer.
        spec_path.unlink()
        database.reset_mock()
        with pytest.raises(provision.UnknownOutcome, match="spec missing or changed"):
            backend.resume(state.lane, lambda: None)
        database.assert_not_called()
        assert not spec_path.exists()


def _resume_prerequisites(monkeypatch, lane, entries, rule_id):
    get = Mock(return_value=Mock(spec=SemanticRecord))
    get.return_value.data_type = "rule"
    get.return_value.writer = "extraction"
    get.return_value.superseded = False
    get.return_value.payload = local._DEFAULT_NOTES_RULE.model_dump(mode="json")
    monkeypatch.setattr(
        local,
        "StorageService",
        lambda _dsn: SimpleNamespace(client=lambda _: SimpleNamespace(get=get)),
    )
    broker = local.relay_config(lane)
    principal = entries["recording"]["id"]
    filters = ["synthetic"]
    row = (
        principal,
        "extraction",
        "c_" + "b" * 48,
        json.dumps(
            {
                "start_seq": 1,
                "filters": filters,
                "from_beginning": False,
                "event_types": ["data_changed", "reevaluation_requested"],
            }
        ),
        broker.destination,
        True,
        True,
    )

    @contextmanager
    def connection(_dsn):
        yield SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchone=lambda: row))

    monkeypatch.setattr(local, "connection", connection)
    monkeypatch.setattr(local, "authenticate", lambda *_: SimpleNamespace(id=principal))
    monkeypatch.setattr(local, "registry_from_db", lambda _: None)
    monkeypatch.setattr(local, "approved_filters", lambda *_: filters)
