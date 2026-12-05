"""Test-only assembly for stock Runtime.run(--once). Never a deployment attestor.

Retained storage-only lanes: existing-account manifest pins, directory reads,
owner/slot locks, extension admission, worker invocation and writes are real. No
fresh provision, Docker API namespace, recording, inference or extraction services.
"""

import hashlib
import json
import os
import sys
from threading import Event

from ear_api.multiuser import MultiuserSettings
from ear_storage_client.remote import RemoteStorageClient
from existing_accounts import ExistingAccounts, account_digest
from fair_slot import FairSlot, Readiness
from managed_directory_client import ManagedDirectoryClient
from managed_directory_worker import _handle, _request, frame
from managed_module_tick import Extensions
from managed_runtime import ExistingRuntime, MappedRuntime, MappedWork, Runtime
from provision_accounts import HostConfig, HostInventory
from pydantic import SecretStr


def dump(path, data):
    with path.open("x", encoding="utf8") as f:
        json.dump(data, f)
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def private(path):
    path.mkdir(mode=0o700)
    return path


def build(owner, cfg, worker_bindings):
    settings = MultiuserSettings.model_validate(cfg)
    accounts = settings.accounts
    root = owner.parent
    api_resources = private(root / "mapped-resources")
    root_control = private(owner / "control")
    published = private(root / "api-descriptors")
    manifest_root = private(root / "trusted-existing")
    slot = private(owner / "slot")
    FairSlot(slot, ()).initialize()
    entries = []
    for account in accounts:
        (user,) = account.bindings
        # Pin actual independently authorized endpoint for this retained Storage.
        path = manifest_root / (user.subject + ".json")
        digest = dump(path, {"storage_url": account.storage_url, "module": "api"})
        st = path.stat()
        pin = {
            "path": str(path),
            "kind": "file",
            "device": st.st_dev,
            "inode": st.st_ino,
            "uid": st.st_uid,
            "gid": st.st_gid,
            "mode": 0o600,
            "sha256": digest,
        }
        modules = {
            name: {"state": "pending", "enabled": False}
            for name in ("recording", "gateway", "extraction")
        }
        modules["storage"] = {"state": "bound", "enabled": True}
        entries.append(
            {
                "kind": "existing",
                "subject": user.subject,
                "api_sha256": account_digest(account),
                "storage_url": account.storage_url,
                "resources": {"storage_config": pin},
                "modules": modules,
            }
        )
    manifest = manifest_root / "manifest.json"
    dump(manifest, {"version": 1, "accounts": entries})
    retained = ExistingAccounts(manifest, accounts)
    origin = accounts[0].public_origin
    inv = HostInventory.model_validate(
        {
            "account_directory_file": settings.account_directory_file,
            "managed_runtime_directory": published,
            "managed_runtime_resources_directory": root_control,
            "policy_root": settings.account_module_settings_directory,
            "public_origin": origin,
            "postgres_admin_dsn": SecretStr("not-provisioning"),
            "nats_image": "sha256:" + "0" * 64,
            "approved_model_base_urls": ["https://models.example.test/v1"],
            "recording": {
                "adapter_version": "ear-native/0.1.0+fixture",
                "launcher_argv": (sys.executable, "-I"),
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,
            },
        }
    )
    host_cfg = HostConfig(
        enabled=True, inventory=inv, module_extensions=Extensions(bindings=tuple(worker_bindings))
    )

    class Directory(ManagedDirectoryClient):
        # Same stock framed lifecycle operations and on-disk AccountDirectory,
        # inline transport rather than the real production mapped helper exec.
        def _exchange(self, data):
            assert settings.account_directory_file is not None
            return frame(_handle(settings.account_directory_file, _request(data)))

    authority = Directory([sys.executable])

    class StaticLayout:
        resource_root = api_resources

        def check_view(self, inventory):
            assert (
                inventory is inv and settings.account_directory_file == inv.account_directory_file
            )
            assert settings.account_module_settings_directory == inv.policy_root
            inventory.check_paths(mapped_resource_root=self.resource_root)

        def require_unclaimed(self, subject):
            raise AssertionError("unexpected fresh lane")

        def prepare(self, plan):
            raise AssertionError("unexpected fresh lane")

        def verify(self, plan):
            raise AssertionError("unexpected fresh lane")

        def publish(self, plan, verified):
            raise AssertionError("unexpected fresh lane")

    view = StaticLayout()

    class RetainedOnly:
        def check_launches(self, inventory, directory, layout):
            # NOT an Octopus namespace attestation: only the intended local UID
            # endpoints are used. Actual peer UID is verified again on dispatch.
            assert inventory is inv and directory is authority and layout is view
            return all(
                b.socket_path.stat().st_uid == b.worker_uid != os.geteuid() for b in worker_bindings
            )

        def __call__(self, lane, check):
            raise AssertionError("fresh provisioning forbidden")

        def verify_ready(self, lane, check):
            raise AssertionError("not a newly provisioned lane")

    def verify(binding, check):
        check()
        account = retained.accounts[binding.subject]
        with RemoteStorageClient(
            account.bindings[0].storage_token.get_secret_value(), binding.storage_url, module="api"
        ):
            check()
        return MappedWork(("/bin/false",), lambda: Readiness.DISABLED, lambda _stop, _permit: False)

    mapped = MappedRuntime(
        authority, view, RetainedOnly(), existing=ExistingRuntime(retained, verify)
    )
    host = Runtime(host_cfg, slot, mapped=mapped)

    def once():
        result = host.run(serve=False, stop=Event(), report=lambda _: None)
        assert result.prerequisites == dict.fromkeys(retained.subjects, "verified")
        assert not result.provisioning and FairSlot(slot, ()).pending() is None
        return result.modules

    return once
