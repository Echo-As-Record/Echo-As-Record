"""Stock resume with additive grants. PYTEST_DONT_REWRITE: never display credentials."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from ear_contracts import DataTypeSpec, Registry, new_id
from ear_storage import AuthOperator, StorageService, bootstrap
from ear_storage_client import Context, Create, PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server as postgres_server
from modules.core.storage.tests.test_http_postgres import live_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import extension_grants
    import managed_runtime as runtime
    import provision_accounts as provision
    import provision_local as local
    from fair_slot import FairSlot
    from test_provision_accounts import config
finally:
    sys.path.pop(0)


@pytest.mark.postgres
@pytest.mark.skipif(
    sys.platform != "linux" or os.getuid() == 0, reason="requires non-root Linux account runtime"
)
@pytest.mark.parametrize("mapped", [False, True], ids=["local", "mapped-layout"])
def test_additive_storage_identities_survive_stock_resume(
    postgres_server, tmp_path, monkeypatch, mapped
):
    # No caller-provided DSN: the imported fixture starts a disposable local Docker PG.
    opts = conninfo_to_dict(postgres_server)
    opts.pop("connect_timeout")
    host = config(tmp_path, dsn=make_conninfo("", **opts))
    inventory = host.inventory
    assert inventory is not None
    layout = None
    resource_root = inventory.managed_runtime_resources_directory
    if mapped:
        owner_root = provision.child_directory(tmp_path, "host")
        control = provision.child_directory(owner_root, "lanes")
        inventory = inventory.model_copy(update={"managed_runtime_resources_directory": control})
        host = host.model_copy(update={"inventory": inventory})
        # Only the existing API publication check is a fixture; no namespaces or
        # production mounts are claimed here. _plan computes the real mapped fingerprint.
        layout = Mock(spec=provision.MappedLayoutBackend, resource_root=resource_root)
    else:
        owner_root = inventory.account_directory_file.parent
    root = provision.child_directory(inventory.managed_runtime_resources_directory, "cedar")
    lane = provision.Lane(
        provision._plan(root / "plan.json", "cedar", inventory, layout=layout), root
    )
    slot = provision.child_directory(owner_root if mapped else tmp_path, "recording-slot")
    FairSlot(slot, ()).initialize()

    def check():
        assert root.is_dir()

    dsn = local._database(inventory, lane, check)
    initial = local._identities(dsn, lane, check)
    stock_token = initial["api_user"]["token"]
    stock_id = initial["api_user"]["id"]
    producer, application = "resume_decoder", "resume_view"
    kind = producer + "_result"
    host_path = tmp_path / "host.json"
    doc = host.model_dump(mode="json")
    doc["inventory"]["postgres_admin_dsn"] = inventory.postgres_admin_dsn.get_secret_value()
    provision.write_document(host_path, doc)
    grant_path = tmp_path / "grant.json"
    grant = {
        "version": 1,
        "subject": lane.plan.subject,
        "claim": lane.plan.claim,
        "lane_directory": str(root),
        "producer": producer,
        "application": application,
        "result_type": kind,
    }
    if mapped:
        grant["mapped_resource_root"] = str(resource_root)
    provision.write_document(grant_path, grant)

    def invoke(mode, *, expected=0, path=grant_path):
        result = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).with_name("extension_grants.py")),
                "--host-config",
                str(host_path),
                "--grant",
                str(path),
                mode,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == expected, "unexpected extension grant exit status"
        assert (
            "postgresql" not in result.stderr and stock_token not in result.stderr + result.stdout
        )
        if expected:
            assert result.stderr.startswith("HOLD:")

    invoke("--apply", expected=1)
    assert not (owner_root / "managed-runtime.lock").exists()
    # Create the owner file using the stock owner primitive, exactly as Runtime.run does.
    with runtime._owner_lock(owner_root):
        st = slot.stat()
        provision.write_document(
            owner_root / "managed-runtime-owner.json",
            {
                "version": 1,
                "slot_directory": str(slot),
                "device": st.st_dev,
                "inode": st.st_ino,
                "inventory": lane.plan.fingerprint,
            },
        )
        invoke("--apply", expected=1)
        assert not (root / "extension-grants").exists()
    invoke("--verify", expected=1)
    invoke("--apply")
    state = root / "extension-grants"
    writer = provision.read_document(state / producer / "producer.json")
    viewer = provision.read_document(state / producer / "reader.json")
    assert writer and viewer
    assert provision.read_document(state / "result-readers.json") == {
        "version": 1,
        "readers": {application: viewer["token"]},
    }
    invoke("--verify")
    invoke("--apply")
    record_id = new_id()

    def check_reads(url):
        with RemoteStorageClient(stock_token, url, module="api") as stock:
            with pytest.raises(PermissionDenied):
                stock.query(Query(kind))
            assert not stock.query(Query("activity")).items
        with RemoteStorageClient(viewer["token"], url, module=application) as app:
            result = app.get(record_id)
            assert result and result.payload == {"point": 17}
            with pytest.raises(PermissionDenied):
                app.query(Query("activity"))

    with live_server(StorageService(dsn)) as url:
        with RemoteStorageClient(writer["token"], url, module=producer) as worker:
            worker.write([Create(kind, record_id, {"point": 17})], Context.system()).check()
        check_reads(url)
    resumed = local._database(inventory, lane, check, resume=True)
    entries = local._identities(resumed, lane, check, resume=True)
    assert entries["api_user"]["id"] == stock_id
    # Live requests after a service restart prove the old and independent credentials
    # remain valid, not just that the resumed helper returned a dictionary.
    with live_server(StorageService(resumed)) as url:
        check_reads(url)
    invoke("--verify")
    # Independent addition preserves the old read token and export. Existing module
    # names/types and mismatched pins are never adopted or repaired by --apply.
    second = tmp_path / "second.json"
    provision.write_document(
        second,
        grant
        | {
            "producer": "trace_decoder",
            "application": "trace_view",
            "result_type": "trace_decoder_result",
        },
    )
    invoke("--apply", path=second)
    invoke("--verify")
    exports = provision.read_document(state / "result-readers.json")
    assert (
        exports
        and exports["readers"][application] == viewer["token"]
        and len(exports["readers"]) == 2
    )
    collision = tmp_path / "collision.json"
    provision.write_document(
        collision, grant | {"producer": "other_decoder", "result_type": "other_decoder_result"}
    )
    invoke("--apply", expected=1, path=collision)
    # Orphaned type / namespace from a removed external deployment is not proof
    # that this tool owns it. Reject even before any principal has been issued.
    orphan = "retired_decoder"
    orphan_type = orphan + "_result"
    bootstrap(dsn, Registry({orphan_type: DataTypeSpec(orphan_type, "semantic", orphan)}))
    old_registration = tmp_path / "retired.json"
    provision.write_document(
        old_registration,
        grant | {"producer": orphan, "application": "retired_view", "result_type": orphan_type},
    )
    invoke("--apply", expected=1, path=old_registration)
    assert not (state / orphan).exists()
    # Deliberately broaden the test *extension*, not stock, through the trusted
    # operator. Both modes must report HOLD, not silently restore/rotate a token.
    AuthOperator(dsn).set_grants(viewer["id"], read_types=[kind, "activity"], subscribe_types=[])
    invoke("--verify", expected=1)
    invoke("--apply", expected=1)
    AuthOperator(dsn).set_grants(viewer["id"], read_types=[kind], subscribe_types=[])
    invoke("--verify")
    # Simulate the process losing a response after a durable new issuance. Do not
    # delete receipts to retry: both CLI modes must stop before issuing another token.
    interrupted = tmp_path / "interrupted.json"
    provision.write_document(
        interrupted,
        grant
        | {
            "producer": "interrupted_decoder",
            "application": "interrupted_view",
            "result_type": "interrupted_decoder_result",
        },
    )
    original_issue = AuthOperator.issue_principal

    def lost_reply(self, *args, **kwargs):
        original_issue(self, *args, **kwargs)
        raise TimeoutError("simulated lost reply")

    with monkeypatch.context() as patch:
        patch.setattr(AuthOperator, "issue_principal", lost_reply)
        with pytest.raises(TimeoutError, match="simulated lost reply"):
            extension_grants.apply(host_path, interrupted, verify_only=False)
    assert (state / "interrupted_decoder" / "intent.json").is_file()
    assert not (state / "interrupted_decoder" / "producer.json").exists()
    invoke("--verify", expected=1, path=interrupted)
    invoke("--apply", expected=1, path=interrupted)
    assert provision.read_document(state / "result-readers.json") == exports
