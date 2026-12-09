"""Test the released private database with EAR's existing account database provisioner."""

from __future__ import annotations

import os
import runpy
import secrets
import sys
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


def test_stock_database_provisioner_with_relocated_archive(tmp_path, monkeypatch):
    candidate = os.environ.get("EAR_PORTABLE_DATABASE_ARCHIVE")
    if not candidate:
        pytest.skip("requires a native archive built with the pinned database component")
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    import provision_accounts as provision
    import provision_local as local

    with tarfile.open(candidate) as tar:
        tar.extractall(tmp_path / "relocated", filter="data")
    release = tmp_path / "relocated/ear-portable"
    if expected := os.environ.get("EAR_PORTABLE_SOURCE_COMMIT"):
        assert (release / "SOURCE_COMMIT").read_text().strip() == expected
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
        for restart in (False, True):
            with open_cluster(release / "postgresql", root, instance) as admin:
                inv = provision.HostInventory.model_validate(
                    {
                        "account_directory_file": identity / "accounts.json",
                        "managed_runtime_directory": published,
                        "managed_runtime_resources_directory": resources,
                        "policy_root": policy,
                        "postgres_admin_dsn": admin,
                        "postgres_socket_root": root / "run",
                        "public_origin": "http://127.0.0.1:18186",
                        "nats_image": "sha256:" + "a" * 64,
                        "account_models_disabled": True,
                        "approved_model_base_urls": [],
                        "recording": {
                            "adapter_version": "ear-native/0.1.0+fixture",
                            "launcher_argv": [sys.executable],
                            "ffmpeg_path": sys.executable,
                            "ffprobe_path": sys.executable,
                        },
                    }
                )
                lanes = [
                    provision.Lane(
                        provision._plan(resources / n / "plan.json", n, inv), resources / n
                    )
                    for n in names
                ]
                dsns = [local._database(inv, lane, lambda: None, resume=restart) for lane in lanes]
                for index, dsn in enumerate(dsns):
                    with psycopg.connect(dsn) as conn:
                        if not restart:
                            conn.execute("CREATE TABLE acceptance_marker (name text PRIMARY KEY)")
                            conn.execute(
                                "INSERT INTO acceptance_marker VALUES (%s)", (names[index],)
                            )
                        assert conn.execute("SELECT name FROM acceptance_marker").fetchall() == [
                            (names[index],)
                        ]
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
