"""Offline, single-lane additive Storage grants. No SQL or credentials from arguments.

Run with the stock deployment stopped and the trusted deployment identity. Missing or
ambiguous receipts never authorize adoption, reissue or repair. No revoke/force mode.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from ear_api.account_module_controls import STOCK_MODULES
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.models import decode_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_contracts import DataTypeSpec, Registry
from ear_storage import AuthOperator, bootstrap
from ear_storage.auth import authenticate, token_digest
from ear_storage.repository import registry_from_db
from ear_storage.schema import connection
from managed_runtime import _mapped_owner_root
from provision_accounts import (
    HostConfig,
    HostInventory,
    Lane,
    Plan,
    _mapped_fingerprint,
    child_directory,
    read_document,
    write_document,
)
from provision_local import _database, _identities
from pydantic import BaseModel, ConfigDict, Field

_ID = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    version: Literal[1]
    subject: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    claim: str = Field(pattern=r"^[a-f0-9]{24}$")
    lane_directory: Path
    mapped_resource_root: Path | None = None
    producer: str = Field(pattern=_ID, max_length=48)
    application: str = Field(pattern=_ID, max_length=55)
    result_type: str = Field(pattern=_ID, max_length=63)


class Hold(RuntimeError):
    pass


def _check(ok: bool) -> None:
    if not ok:
        raise Hold("grant state unavailable or differs")


def _verify(dsn: str, path: Path, g: Grant) -> dict:
    with connection(dsn) as db:
        registry = registry_from_db(db)
        owned = {
            s.name for s in registry.data_types.values() if s.writer in (g.producer, g.application)
        }
        _check(
            owned == {g.result_type}
            and registry.get(g.result_type) == DataTypeSpec(g.result_type, "semantic", g.producer)
            and not registry.is_core(g.result_type)
        )
        _check(
            not any(
                {g.producer, g.application}.intersection(p)
                for p in registry.event_publishers.values()
            )
        )
        _check(
            not db.execute(
                "SELECT 1 FROM storage.module_lifecycle WHERE module=ANY(%s)",
                ([g.producer, g.application],),
            ).fetchone()
        )
        for role, module, reads in [
            ("producer", g.producer, set()),
            ("reader", g.application, {g.result_type}),
        ]:
            receipt = read_document(path / (role + ".json"))
            if (
                receipt is None
                or set(receipt) != {"id", "module", "token"}
                or receipt["module"] != module
            ):
                raise Hold
            principal = authenticate(db, token_digest(receipt["token"]))
            _check(
                principal.id == receipt["id"]
                and principal.module == module
                and not principal.admin
                and principal.read_types == reads
                and not principal.subscribe_types
            )
            _check(
                db.execute(
                    "SELECT id FROM storage.principals WHERE module=%s", (module,)
                ).fetchall()
                == [(principal.id,)]
            )
        assert receipt is not None
        return receipt


def apply(host_config: Path, grant_file: Path, *, verify_only: bool) -> None:
    host = HostConfig.model_validate(read_document(host_config))
    g = Grant.model_validate(read_document(grant_file))
    _check(host.enabled and host.inventory is not None)
    assert host.inventory is not None
    root = g.lane_directory
    require_private_settings_root(root)
    _check(
        root == host.inventory.managed_runtime_resources_directory / g.subject
        and g.producer != g.application
        and not (STOCK_MODULES & {g.producer, g.application})
        and g.result_type.startswith(g.producer + "_")
    )
    plan = Plan.model_validate(read_document(root / "plan.json"))
    _check((plan.subject, plan.claim) == (g.subject, g.claim))
    lane = Lane(plan, root)

    with _offline(host.inventory, lane, g):
        _locked_apply(host.inventory, lane, g, verify_only=verify_only)


@contextmanager
def _offline(inventory: HostInventory, lane: Lane, g: Grant):
    mapped = g.mapped_resource_root
    if mapped is None:
        inventory.check_paths()
        fingerprint = inventory.fingerprint()
        owner = inventory.account_directory_file.parent
    else:
        fingerprint = _mapped_fingerprint(inventory, mapped)
        owner = inventory.managed_runtime_resources_directory.parent
    _check(lane.plan.fingerprint == fingerprint)
    require_private_settings_root(owner)
    with _directory(owner, trusted_parents=True) as parent:
        fd = os.open(
            "managed-runtime.lock",
            os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent,
        )
        try:
            info = os.fstat(fd)
            _check(
                stat.S_ISREG(info.st_mode)
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == os.geteuid()
                and info.st_nlink == 1
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _check(
                os.path.samestat(
                    info, os.stat("managed-runtime.lock", dir_fd=parent, follow_symlinks=False)
                )
            )
            binding = read_document(owner / "managed-runtime-owner.json")
            if binding is None:
                raise Hold
            slot = Path(binding["slot_directory"])
            require_private_settings_root(slot)
            current = slot.stat()
            _check(
                binding
                == {
                    "version": 1,
                    "slot_directory": str(slot),
                    "device": current.st_dev,
                    "inode": current.st_ino,
                    "inventory": fingerprint,
                }
            )
            if mapped is not None:
                _check(owner == _mapped_owner_root(inventory, mapped, slot))
            yield
        finally:
            os.close(fd)


def _locked_apply(inventory: HostInventory, lane: Lane, g: Grant, *, verify_only: bool) -> None:
    root = lane.root
    plan = lane.plan

    def check():
        _check(Plan.model_validate(read_document(root / "plan.json")) == plan)

    dsn = _database(inventory, lane, check, resume=True)
    stock = _identities(dsn, lane, check, resume=True)
    marker = {**g.model_dump(mode="json"), "api_user_id": stock["api_user"]["id"]}
    # Fixed deployment-tool lock in this lane DB only, never held by business requests.
    with connection(dsn) as coordinator, coordinator.transaction():
        _check(
            coordinator.execute("SELECT pg_try_advisory_xact_lock(2147483550, 75)").fetchone()
            == (True,)
        )
        state = root / "extension-grants"
        if verify_only:
            require_private_settings_root(state)
        else:
            state = child_directory(root, "extension-grants")
        pair = state / g.producer
        index = PrivateSettingsFile(
            state / "result-readers.json",
            65536,
            "extension_index_unavailable",
            trusted_parents=True,
        )
        # A corrupt export or any partial receipt never authorizes fresh issuance.
        readers = {}
        existing = False
        for path in state.iterdir():
            if path.name == "result-readers.json":
                continue
            require_private_settings_root(path)
            intent = read_document(path / "intent.json")
            if intent is None or intent.get("api_user_id") != marker["api_user_id"]:
                raise Hold
            old = Grant.model_validate({k: v for k, v in intent.items() if k != "api_user_id"})
            _check(
                (old.subject, old.claim, old.lane_directory, old.producer)
                == (g.subject, g.claim, root, path.name)
            )
            _check(
                read_document(path / "complete.json") == intent and old.application not in readers
            )
            readers[old.application] = _verify(dsn, path, old)["token"]
            if path == pair:
                _check(intent == marker)
                existing = True
        with index.locked(write=False) as fd:
            raw = index.read(fd)
        before = {"version": 1, "readers": readers}
        _check(
            (not readers and raw is None) or (raw is not None and decode_json_object(raw) == before)
        )
        if existing:
            return
        _check(not verify_only and g.application not in readers)
        with connection(dsn) as db:
            _check(
                not db.execute(
                    "SELECT 1 FROM storage.modules WHERE module=ANY(%s)",
                    ([g.producer, g.application],),
                ).fetchone()
            )
            _check(g.result_type not in registry_from_db(db))
        pair = child_directory(state, g.producer)
        write_document(pair / "intent.json", marker)
        spec = DataTypeSpec(g.result_type, "semantic", g.producer)
        bootstrap(dsn, Registry({g.result_type: spec}), additional_modules=[g.application])
        operator = AuthOperator(dsn)
        for role, module, reads in [
            ("producer", g.producer, []),
            ("reader", g.application, [g.result_type]),
        ]:
            identity = operator.issue_principal(module, read_types=reads)
            write_document(
                pair / (role + ".json"),
                {"id": identity.principal_id, "module": module, "token": identity.token},
            )
        reader = _verify(dsn, pair, g)
        _identities(dsn, lane, check, resume=True)
        # CAS the aggregate. Never overwrite old grants to reconcile a changed file.
        from provision_accounts import _encode

        with index.locked(write=True) as fd:
            _check(index.read(fd) == raw)
            readers[g.application] = reader["token"]
            index.write(fd, _encode({"version": 1, "readers": readers}))
        write_document(pair / "complete.json", marker)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-config", type=Path, required=True)
    parser.add_argument("--grant", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    try:
        _check(
            os.geteuid() != 0
            and all(
                p.is_absolute() and p.resolve(strict=True) == p
                for p in (args.host_config, args.grant)
            )
        )
        apply(args.host_config, args.grant, verify_only=args.verify)
    except Exception:
        print(
            "HOLD: grant state did not verify; do not reissue credentials or clear receipts",
            file=sys.stderr,
        )
        return 1
    print("verified: scoped extension identities and reader export")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
