"""Test the released private database with EAR's existing account database provisioner."""

from __future__ import annotations

import hashlib
import os
import runpy
import secrets
import tarfile
import tempfile
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy/portable/native"


def test_substituted_postgres_archive_is_not_unpacked(tmp_path):
    archive = tmp_path / "source.tar.bz2"
    archive.write_bytes(b"wrong PostgreSQL source")
    with pytest.raises(ValueError, match="wrong PostgreSQL"):
        runpy.run_path(str(NATIVE / "build_postgres.py"))["build_postgres"](
            archive, tmp_path / "scratch", tmp_path / "output"
        )
    assert not (tmp_path / "scratch").exists() and not (tmp_path / "output").exists()


@pytest.mark.parametrize("boundary", ["native-namespace-v1", "compose-uid-v1"])
def test_cold_reconciliation_never_publishes_a_partial_store(tmp_path, monkeypatch, boundary):
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    import provision_accounts as provision
    from ear_api.account_directory import AccountDirectory
    from ear_api.portable_bootstrap import initialize

    roots = [
        tmp_path / n
        for n in ("data", "cfg", "handoff", "registry", "resources", "policy", "socket")
    ]
    for path in roots:
        path.mkdir(mode=0o700)
    data, cfg, handoff, registry, resources, policy, sockets = roots
    initialize(data, cfg / "api.json", handoff / "owner.json", 18186)
    import json

    owner = json.loads((handoff / "owner.json").read_bytes())["credential"]
    directory = AccountDirectory(data / "identity/accounts.json")
    account = directory.create(owner, subject="ordinary").credential
    assert directory.request_initialization(account) == "pending"
    inv = provision.PortableInventory.model_validate(
        {
            "instance_id": (data / ".ear-portable-instance-v1").read_text().strip(),
            "account_directory_file": data / "identity/accounts.json",
            "managed_runtime_directory": registry,
            "managed_runtime_resources_directory": resources,
            "policy_root": policy,
            "public_origin": "http://127.0.0.1:18186",
            "postgres_socket_root": sockets,
            "postgres_admin_dsn": "not-connected",
            "boundary": boundary,
            "nats_server_sha256": secrets.token_hex(32),
        }
    )
    claims = []

    def unavailable(lane, check):
        check()
        claims.append(lane.plan.claim)
        raise provision.UnknownOutcome("missing service ownership evidence")

    for _ in range(2):
        assert provision.reconcile_once(provision.PortableConfig(inv), directory, unavailable) == {
            "ordinary": "unknown"
        }
        assert directory.runtime_status("ordinary") == ("active", "pending")
        assert not list(registry.iterdir())
    assert len(claims) == 2 and claims[0] == claims[1]
    wrong = inv.model_copy(update={"instance_id": secrets.token_hex(16)})
    assert provision.reconcile_once(provision.PortableConfig(wrong), directory, unavailable) == {
        "ordinary": "unknown"
    }
    assert len(claims) == 2


def test_stock_database_provisioner_with_relocated_archive(tmp_path, monkeypatch):
    candidate = os.environ.get("EAR_PORTABLE_DATABASE_ARCHIVE")
    if not candidate:
        pytest.skip("requires a native archive built with the pinned database component")
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    import provision_accounts as provision
    import provision_local as local
    from ear_contracts import SemanticRecord
    from ear_storage import StorageService

    with tarfile.open(candidate) as tar:
        tar.extractall(tmp_path / "relocated", filter="data")
    release = tmp_path / "relocated/ear-portable"
    if expected := os.environ.get("EAR_PORTABLE_SOURCE_COMMIT"):
        assert (release / "SOURCE_COMMIT").read_text().strip() == expected
    with (release / "nats/nats-server").open("rb") as broker:
        broker_digest = hashlib.file_digest(broker, "sha256").hexdigest()
    open_cluster = runpy.run_path(str(release / "cluster.py"))["open_cluster"]
    # Keep the socket path within the OS limit regardless of pytest node ID length.
    with tempfile.TemporaryDirectory(prefix="ear-pg-") as short:
        root = Path(short)
        instance = secrets.token_hex(16)
        identity, published, resources, policy = [
            tmp_path / x for x in ("id", "reg", "lanes", "policy")
        ]
        for directory in (identity, published, resources, policy):
            directory.mkdir(mode=0o700)
        names = ("account-a", "account-b")
        for n in names:
            (resources / n).mkdir(mode=0o700)
        ids = []
        for restart in (False, True):
            with open_cluster(release / "postgresql", root, instance) as admin:
                inv = provision.PortableInventory.model_validate(
                    {
                        "account_directory_file": identity / "accounts.json",
                        "managed_runtime_directory": published,
                        "managed_runtime_resources_directory": resources,
                        "policy_root": policy,
                        "postgres_admin_dsn": admin,
                        "postgres_socket_root": root / "run",
                        "public_origin": "http://127.0.0.1:18186",
                        "instance_id": instance,
                        "nats_server_sha256": broker_digest,
                        "boundary": "native-namespace-v1",
                    }
                )
                lanes = [
                    provision.Lane(
                        provision._plan(resources / n / "plan.json", n, inv), resources / n
                    )
                    for n in names
                ]
                dsns = [local._database(inv, lane, lambda: None, resume=restart) for lane in lanes]
                grants = [
                    local._identities(dsn, lane, lambda: None, resume=restart)
                    for dsn, lane in zip(dsns, lanes, strict=True)
                ]
                if not restart:
                    for dsn, lane, grant in zip(dsns, lanes, grants, strict=True):
                        ids.append(
                            local._notes_rule(dsn, lane, grant["extraction"]["token"], lambda: None)
                        )
                    assert ids[0] != ids[1]
                for index, dsn in enumerate(dsns):
                    client = StorageService(dsn).client(grants[index]["extraction"]["token"])
                    own = client.get(ids[index])
                    assert (
                        isinstance(own, SemanticRecord)
                        and own.data_type == "rule"
                        and own.writer == "extraction"
                    )
                    assert client.get(ids[1 - index]) is None
                    with pytest.raises(
                        psycopg.OperationalError, match="permission denied for database"
                    ):
                        psycopg.connect(make_conninfo(dsn, dbname=lanes[1 - index].plan.name))
                with (
                    pytest.raises(BlockingIOError),
                    open_cluster(release / "postgresql", root, instance),
                ):
                    pytest.fail("second cluster manager took ownership")
        with (
            pytest.raises(ValueError, match="identity mismatch"),
            open_cluster(release / "postgresql", root, secrets.token_hex(16)),
        ):
            pytest.fail("foreign instance adopted the cluster")
        (root / "cluster.json").unlink()
        with (
            pytest.raises(ValueError, match="partial"),
            open_cluster(release / "postgresql", root, instance),
        ):
            pytest.fail("partial state adopted")
