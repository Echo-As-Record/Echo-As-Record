"""Actual portable worker services + broker, not a readiness stub."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import closing
from functools import partial
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_real_account_services(monkeypatch):
    release = os.environ.get("EAR_PORTABLE_SERVICE_RELEASE")
    helper = os.environ.get("EAR_PORTABLE_BWRAP")
    if not release or not helper:
        pytest.skip("needs unpacked release and supported Bubblewrap")
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    monkeypatch.syspath_prepend(str(ROOT))
    import shutil

    import provision_accounts as pa
    from ear_api.account_directory import AccountDirectory
    from ear_api.portable_bootstrap import initialize

    from deploy.portable.isolation.rootfs import build_rootfs
    from deploy.portable.native.cluster import open_cluster
    from deploy.portable.runtime import Backend, http, native_worker

    release = Path(release)
    binary = release / "nats/nats-server"
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="lane-") as base:
        root = Path(base)
        rootfs = root / "rootfs"
        build_rootfs(release / "python", rootfs)
        site = rootfs / "python/lib/python3.12/site-packages"
        shutil.copyfile(ROOT / "deploy/portable/service.py", rootfs / "service.py")
        shutil.copyfile(
            ROOT / "deploy/account-runtime/account_model_policy.py",
            site / "account_model_policy.py",
        )
        for module, name in [
            ("storage", "relay"),
            ("storage", "consumer_broker"),
            ("llm_gateway", "journal"),
        ]:
            rel = f"ear_{module}/{name}.py"
            (site / rel).chmod(0o600)
            shutil.copyfile(ROOT / f"modules/core/{module}/src" / rel, site / rel)
        for name in (
            "data",
            "cfg",
            "handoff",
            "resources",
            "registry",
            "policy",
            "pg",
            "sockets",
            "brokers",
        ):
            (root / name).mkdir(mode=0o700)
        initialize(root / "data", root / "cfg/api.json", root / "handoff/owner.json", 18186)
        instance = (root / "data/.ear-portable-instance-v1").read_text().strip()
        owner = json.loads((root / "handoff/owner.json").read_bytes())["credential"]
        directory = AccountDirectory(root / "data/identity/accounts.json")
        subjects = ["alpha", "beta"]
        for subject in subjects:
            token = directory.create(owner, subject=subject).credential
            assert directory.request_initialization(token) == "pending"
        pg = root / ("long-data-directory-" * 7)
        pg.mkdir(mode=0o700)
        for resume in (False, True):
            with open_cluster(release / "postgresql", pg, instance) as admin:
                inv = pa.PortableInventory.model_validate(
                    dict(
                        instance_id=instance,
                        account_directory_file=root / "data/identity/accounts.json",
                        managed_runtime_directory=root / "registry",
                        managed_runtime_resources_directory=root / "resources",
                        policy_root=root / "policy",
                        public_origin="http://127.0.0.1:18186",
                        postgres_socket_root=pg / "run",
                        postgres_admin_dsn=admin,
                        boundary="native-namespace-v1",
                        nats_server_sha256=digest,
                    )
                )
                worker = partial(native_worker, Path(helper), rootfs, pg / "run")
                with closing(
                    Backend(inv, binary, root / "brokers", root / "sockets", worker)
                ) as backend:
                    for name in subjects:
                        if resume:
                            lane_root = root / "resources" / name
                            lane = pa.Lane(
                                pa.Plan.model_validate(pa.read_document(lane_root / "plan.json")),
                                lane_root,
                            )
                            backend(lane, lambda: None, resume=True)
                        else:
                            pa._reconcile_lane(inv, directory, backend, name, lambda: False, None)
                        assert directory.runtime_status(name) == ("active", "ready")
                    for subject in subjects:
                        with (
                            http(root / "sockets" / (subject + ".sock")) as tr,
                            httpx.Client(transport=tr) as client,
                        ):
                            for other in subjects:
                                verified = backend.live[other][3]
                                resp = client.get(
                                    "http://127.0.0.1/v1/identity",
                                    headers={"Authorization": "Bearer " + verified.storage_token},
                                )
                                assert resp.status_code == (200 if other == subject else 401)


def test_private_lease_refuses_foreign_or_unverifiable_mount(tmp_path, monkeypatch):
    from ear_api import account_directory as directory
    from ear_api.directory_primitives import GatewayError

    fd = os.open(tmp_path, os.O_DIRECTORY)
    try:
        lease = directory.AccountDirectory._lease_fd(fd, "example", create=True)
        os.close(lease)
        monkeypatch.setattr(directory, "_mount_id", lambda value: 1 if value == fd else 2)
        with pytest.raises(GatewayError):
            directory.AccountDirectory._lease_fd(fd, "example", create=False)

        def failed(_):
            raise ValueError("unavailable")

        monkeypatch.setattr(directory, "_mount_id", failed)
        with pytest.raises(GatewayError):
            directory.AccountDirectory._lease_fd(fd, "example", create=False)
    finally:
        os.close(fd)
