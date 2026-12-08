"""Private, non-CLI, single-owner fresh mapped C32 deletion executor.

Call only at a quiescent boundary of the trusted resident scheduler. ``guard``
raises unless directory deletion revision, logical→physical exclusive binding,
API view, admission fences and all in-flight work remain proven. Never call for
a retained/legacy/module-extension binding. API inputs cannot supply paths, SQL,
Docker IDs or cleanup commands. Operator topology changes must be excluded.

The external journal stores no lane credentials, DTOs or business content. All
adapters capture and validate their exclusive resources before the first erase.
Every durable phase is replayed on the same identities; successful return needs
live postchecks including after an uncertain final reply. No filesystem-wide
sweep or repair of missing initialization receipts. Backups are not in scope.

Evidence budget (not an account-count limit): the host-control manifest holds
at most 32,768 file/directory identities, depth 64; the private atomic journal
is limited to 4 MiB. Stock control files and stock JetStream data only. If
unsupported contents, topology or a budget blocks cleanup, retain proof and
revocation; an operator must reconcile ownership or upgrade the manifest format
before retrying the same request. Never discard journals or mark it complete.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable
from pathlib import Path

import fresh_purge_tree as tree
from ear_api.directory_primitives import decode_json_object
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile
from fresh_purge_broker import FreshBroker
from fresh_purge_database import FreshDatabase
from fresh_purge_ledger import verify_pending_ledger
from fresh_purge_seed import FreshSeed
from provision_accounts import (
    Lane,
    Plan,
    _encode,
    _mapped_fingerprint,
    _require_control_lane,
    _standby_pool,
    read_document,
)
from purge_progress import PurgeInProgress


class PurgeBlocked(RuntimeError):
    """Safe fixed stage label only. Never include child output, SQL or filesystem data."""


def _require(ok):
    if not ok:
        raise PurgeBlocked("fresh purge ownership unproven")


def _missing(path):
    # lexists() suppresses PermissionError as well as ENOENT; never do that here.
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _no_seed(control, subject):
    pool = _standby_pool(control)
    if not _missing(pool):
        require_private_settings_root(pool)
        for name in ("available", "building"):
            path = pool / name
            if not _missing(path):
                require_private_settings_root(path)
                assigned = read_document(path / "plan.json")
                _require(assigned is None or assigned.get("subject") != subject)
        claims = pool / "claims"
        if not _missing(claims):
            require_private_settings_root(claims)
            _require(_missing(claims / (subject + ".json")))


def _plan_ref(plan):
    # Only this projection may outlive removal of plan.json. Never persist the
    # NATS token, password or binding bearer in the destruction receipt.
    return {
        k: getattr(plan, k)
        for k in ("subject", "claim", "fingerprint", "storage_port", "gateway_port", "nats_port")
    }


def _postcheck_lane(projection, root):
    # Only identifiers can be needed at this point. No credential can be used
    # to resurrect or interact with the retired lane.
    sentinel = "0" * 43
    return Lane(
        Plan.model_validate(
            {
                **projection,
                "binding_token": sentinel,
                "pg_password": sentinel,
                "nats_token": sentinel,
            }
        ),
        root,
    )


def _unique(control, lane, fingerprint):
    ports = {lane.plan.storage_port, lane.plan.gateway_port, lane.plan.nats_port}
    _require(len(ports) == 3)
    for peer in control.iterdir():
        if peer != lane.root:
            require_private_settings_root(peer)
            other = Plan.model_validate(read_document(peer / "plan.json"))
            _require(
                other.subject == peer.name
                and other.fingerprint == fingerprint
                and other.claim != lane.plan.claim
                and ports.isdisjoint({other.storage_port, other.gateway_port, other.nats_port})
            )


def purge_fresh_lane(
    inventory,
    *,
    logical_subject: str,
    physical_subject: str,
    revision: int,
    journal_root: Path,
    mapped_resource_root: Path,
    guard: Callable[[], None],
    services,
    mapped,
    devices,
    never_initialized: bool = False,
    pending_without_plan: bool = False,
    broker_target=None,
    database_cluster=None,
) -> None:
    """All adapters mandatory. None means proven removed; any uncertainty raises.

    ``never_initialized`` is affirmative authoritative directory evidence, NOT
    a synonym for 'plan not found'. ``services`` owns systemd/UDS drain; ``mapped``
    and ``devices`` own API UID and optional per-device resources respectively.
    """
    stage = "admission"
    try:

        def check():
            _require(guard() is None)

        check()
        _require(
            os.geteuid() != 0
            and inventory.nats_docker_mode == "octopus-rootless"
            and inventory.api_host_uid == 110000
            and inventory.storage_socket_root is not None
            and inventory.materials_policy_file is None
        )
        _require(type(revision) is int and revision > 0 and type(never_initialized) is bool)
        _require(
            type(pending_without_plan) is bool and not (pending_without_plan and never_initialized)
        )
        for s in (logical_subject, physical_subject):
            _require(type(s) is str and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", s))
        _require(
            not logical_subject.startswith("earslot_")
            and (physical_subject == logical_subject or physical_subject.startswith("earslot_"))
        )
        control = inventory.managed_runtime_resources_directory
        _require(journal_root == control.parent / ("." + control.name + "-purge-v1"))
        require_private_settings_root(control)
        require_private_settings_root(journal_root)
        fp = _mapped_fingerprint(inventory, mapped_resource_root)
        root = control / physical_subject
        if never_initialized:
            _no_seed(control, physical_subject)
        key = {
            "version": 1,
            "logical": logical_subject,
            "physical": physical_subject,
            "fingerprint": fp,
            "never_initialized": never_initialized,
            "pending": pending_without_plan,
        }
        # One logical subject never reused. A different ticket must NOT invent a
        # new empty history for a partially deleted lane; operator review required.
        name = hashlib.sha256(logical_subject.encode()).hexdigest() + ".json"
        store = PrivateSettingsFile(
            journal_root / name, 4 << 20, "purge_journal_unavailable", trusted_parents=True
        )
        _require((broker_target is None) == (database_cluster is None))
        if broker_target is None:
            broker, database = FreshBroker(inventory), FreshDatabase(inventory)
        else:
            _require(
                broker_target.fresh
                and isinstance(database_cluster, str)
                and re.fullmatch(r"[0-9]+", database_cluster)
            )
            broker = FreshBroker(inventory, target=broker_target)
            database = FreshDatabase(inventory, cluster=database_cluster)
        steps = {
            "services": services,
            "devices": devices,
            "mapped": mapped,
            "broker": broker,
            "database": database,
            "seed": FreshSeed(inventory),
        }
        with store.locked(write=True) as fd:
            raw = store.read(fd)

            def save():
                check()
                store.write(fd, _encode(j))

            if raw is not None:
                j = decode_json_object(raw, max_bytes=4 << 20)
                _require(j["ticket"] == key and j["capture_revision"] <= j["revision"] <= revision)
                # Retrying an irrevocably removed, never-recycled identity only
                # reconfirms the same captured resources. Never rediscover from
                # a new caller-provided revision or erase a recreated object.
                if revision > j["revision"]:
                    j["revision"] = revision
                    save()
                # Previous replace may have landed immediately before failed fsync.
                os.fsync(fd)
            elif never_initialized or (pending_without_plan and _missing(root)):
                _require(
                    logical_subject == physical_subject
                    and _missing(root)
                    and services.uninitialized_absent(physical_subject) is True
                )
                j = {
                    "ticket": key,
                    "empty": True,
                    "idx": 0,
                    "revision": revision,
                    "capture_revision": revision,
                }
                save()
            else:
                stage = "preflight"
                pin = tree.root_pin(root)
                lane = Lane(Plan.model_validate(read_document(root / "plan.json")), root)
                _require(lane.plan.subject == physical_subject and lane.plan.fingerprint == fp)
                _require_control_lane(lane)
                _unique(control, lane, fp)
                _require(
                    read_document(root / "layout-attempt.json")
                    == {"version": 1, "claim": lane.plan.claim}
                )
                user = read_document(root / "identities/api_user.json")
                _require(
                    user is not None
                    and read_document(root / "publication-attempt.json")
                    == {
                        "version": 1,
                        "claim": lane.plan.claim,
                        "storage_digest": hashlib.sha256(user["token"].encode()).hexdigest(),
                    }
                )
                owners = []
                if getattr(lane.plan, "fresh_attribution", None) is not None:
                    # Imported only for the newer split-ownership plan format;
                    # original fresh C32 deployments do not have these files.
                    from provision_local import (
                        _OWNERS,
                        _attribution_files,
                        _stock_worker,
                        verify_blank_attribution,
                    )

                    entries = {}
                    for owner in _OWNERS:
                        credential = read_document(root / "identities" / (owner + ".json"))
                        _require(credential is not None)
                        entries[owner] = credential
                        cfg = _attribution_files(lane, owner, entries, prepare=False)
                        state = _stock_worker().State(cfg, existing_only=True)
                        state.close()  # No active pump; no journal initialization.
                    verify_blank_attribution(lane, entries)  # No pending durable writes.
                    owners = list(_OWNERS)
                tree.scan(
                    root, pin, owners=owners
                )  # Reject unsafe descendants before draining services.
                stable = tree.scan(root, pin, stable=True, owners=owners)
                proofs = {}
                for n, adapter in steps.items():
                    # Gateway shutdown can checkpoint its mapped SQLite journal.
                    # Capture its final immutable file set only AFTER verified drain.
                    if n == "mapped":
                        continue
                    stage = n + "_preflight"
                    check()
                    proofs[n] = adapter.capture(lane)
                    _require(type(proofs[n]) is dict)
                _require(stable == tree.scan(root, pin, stable=True, owners=owners))
                j = {
                    "ticket": key,
                    "capture_revision": revision,
                    "revision": revision,
                    "idx": 0,
                    "lane": _plan_ref(lane.plan),
                    "pin": pin,
                    "stable": stable,
                    "owners": owners,
                    "proofs": proofs,
                }
                save()
            if j.get("empty"):
                if pending_without_plan:
                    stage = "pending_ledger"
                    if broker_target is None:
                        verify_pending_ledger(inventory, physical_subject, fp, check)
                    else:
                        verify_pending_ledger(
                            inventory, physical_subject, fp, check, broker=broker, database=database
                        )
                stage = "never_initialized"
                _require(
                    logical_subject == physical_subject
                    and _missing(root)
                    and services.uninitialized_absent(physical_subject) is True
                )
                empty_adapters = {"devices": devices, "mapped": mapped}
                if "proofs" not in j:
                    _require(j["idx"] == 0)
                    proofs = {}
                    for n, adapter in empty_adapters.items():
                        check()
                        proofs[n] = adapter.capture(None)
                        _require(type(proofs[n]) is dict)
                    j["proofs"] = proofs
                    save()
                for i, (n, adapter) in enumerate(empty_adapters.items()):
                    proof = j["proofs"][n]
                    if j["idx"] == i:
                        check()
                        adapter.remove(None, proof, check)
                        _require(adapter.absent(None, proof) is True)
                        j["idx"] += 1
                        save()
                check()
                _require(
                    j["idx"] == 2
                    and _missing(root)
                    and services.uninitialized_absent(physical_subject) is True
                    and all(
                        a.absent(None, j["proofs"][n]) is True for n, a in empty_adapters.items()
                    )
                )
                return
            ref = _postcheck_lane(j["lane"], root)
            _require(ref.plan.subject == physical_subject and ref.plan.fingerprint == fp)
            _unique(control, ref, fp)
            # Do not hydrate any credentials from the journal. Before host erasure
            # they are still available in the original inode-checked control tree.
            if j["idx"] < len(steps):
                _require(
                    tree.root_pin(root) == j["pin"]
                    and tree.scan(root, j["pin"], stable=True, owners=j["owners"]) == j["stable"]
                )
                lane = Lane(Plan.model_validate(read_document(root / "plan.json")), root)
                _require(_plan_ref(lane.plan) == j["lane"])
            else:
                lane = ref
            for i, (n, adapter) in enumerate(steps.items()):
                stage = n
                if i == 1 and "mapped" not in j["proofs"]:
                    stage = "mapped_preflight"
                    _require(
                        j["idx"] == 1 and services.absent(lane, j["proofs"]["services"]) is True
                    )
                    check()
                    j["proofs"]["mapped"] = mapped.capture(lane)
                    _require(type(j["proofs"]["mapped"]) is dict)
                    save()
                proof = j["proofs"][n]
                if j["idx"] == i:
                    check()
                    adapter.remove(lane, proof, check)
                    _require(adapter.absent(lane, proof) is True)
                    j["idx"] += 1
                    save()
                else:
                    verify = (
                        services.post_erase_absent
                        if n == "services" and "sealed" in j
                        else adapter.absent
                    )
                    _require(j["idx"] > i and verify(lane, proof) is True)
            stage = "control"
            if "sealed" not in j:
                _require(
                    j["idx"] == len(steps)
                    and tree.scan(root, j["pin"], stable=True, owners=j["owners"]) == j["stable"]
                )
                j["sealed"] = tree.scan(root, j["pin"], owners=j["owners"])
                save()
            check()
            if not _missing(root):
                _require(not j.get("cleared"))
                sealed = set(j["sealed"])
                # Refuse any novel member/identity before the first unlink or on
                # recovery. Missing sealed members are a valid partial wipe.
                tree.scan(root, j["pin"], sealed=sealed, owners=j["owners"])
                check()
                tree.scan(root, j["pin"], sealed=sealed, erase=True, owners=j["owners"])
            with _directory(control, trusted_parents=True) as parent:
                os.fsync(parent)
            stage = "final_verification"
            if broker_target is not None:
                from clean_network_guard import guard as network_guard

                network_guard(control, fresh=True, retired=ref)
            check()
            _require(
                _missing(root)
                and all(
                    (services.post_erase_absent if n == "services" else a.absent)(
                        ref, j["proofs"][n]
                    )
                    is True
                    for n, a in steps.items()
                )
            )
            _require(j["idx"] == len(steps))
            if not j.get("cleared"):
                j["cleared"] = True
                # Keep nonsecret evidence for an uncertain directory CAS. The
                # erase manifest is no longer authority to erase a reappearing root.
                j["sealed"] = []
                save()
    except PurgeInProgress:
        raise
    except Exception:
        raise PurgeBlocked("fresh_purge_" + stage) from None
