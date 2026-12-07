"""Single-use, operator-filled private PostgreSQL reserve. No service or user is started.

Enable top-level standby_database in the host config. Use this one-shot command once
before accepting new accounts and again after a claim (e.g. from an idle maintenance
job): standby_db.py --fill --config HOST_CONFIG [--mapped-resource-root API_RESOURCE_SOURCE].
Use the same release, unprivileged host UID, inventory and PG environment as runtime.
An empty/in-progress reserve does not hold up normal cold creation. Never delete or
reuse partial/claimed state as a recovery action. The normal owner alone consumes it.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

from ear_api.interaction_paths import (
    _directory,
    _mount_id,
    require_disjoint_settings,
    require_private_settings_root,
)
from provision_accounts import (
    FreshAttribution,
    HostConfig,
    HostInventory,
    MappedLayoutBackend,
    Plan,
    UnknownOutcome,
    _locked,
    _mapped_fingerprint,
    _standby_pool,
    child_directory,
    read_document,
    write_document,
)
from pydantic import BaseModel, ConfigDict, Field


class Seed(BaseModel):
    fresh_attribution: FreshAttribution | None = Field(default=None, exclude_if=lambda v: v is None)
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    claim: str = Field(pattern=r"\A[0-9a-f]{24}\z")
    pg_password: str = Field(pattern=r"\A[A-Za-z0-9_-]{43}\z", repr=False)
    fingerprint: str = Field(pattern=r"\A[0-9a-f]{64}\z")
    inode: int
    device: int

    @property
    def name(self) -> str:
        return "ear_c32_" + self.claim


@dataclass(frozen=True, repr=False)
class Blank:
    plan: Seed
    root: Path


def _pool(inv: HostInventory, mapped_root: Path | None) -> Path:
    control = inv.managed_runtime_resources_directory
    pool = _standby_pool(control)
    require_private_settings_root(control.parent)
    private = [
        control,
        inv.account_directory_file.parent,
        inv.managed_runtime_directory,
        inv.policy_root,
    ]
    if mapped_root is not None:
        private.append(mapped_root)
    if inv.storage_socket_root is not None:
        private.append(inv.storage_socket_root)
    if inv.materials_policy_file is not None:
        private.append(inv.materials_policy_file.parent)
    for path in private:
        require_disjoint_settings((), None, (pool, path), ())
    return pool


def _seed(root: Path, fp: str) -> Seed:
    try:
        seed = Seed.model_validate(read_document(root / "standby-db.json"))
    except ValueError:
        raise UnknownOutcome("standby database receipt missing or changed") from None
    info = root.lstat()
    if (seed.device, seed.inode, seed.fingerprint) != (info.st_dev, info.st_ino, fp):
        raise UnknownOutcome("standby database binding changed")
    return seed


def fill(cfg: HostConfig, mapped_root: Path | None = None) -> str:
    from provision_local import _database, _identities, _notes_rule

    inv = cfg.inventory
    if not cfg.enabled or not cfg.standby_database or inv is None:
        raise ValueError("standby database preparation disabled")
    inv.check_paths(mapped_resource_root=mapped_root)
    pool = _pool(inv, mapped_root)
    fp = inv.fingerprint() if mapped_root is None else _mapped_fingerprint(inv, mapped_root)
    child_directory(pool.parent, pool.name)
    # Serialize producers only; never hold the live resources lock.
    with _locked(pool), _directory(pool, trusted_parents=True) as fd:
        with _directory(inv.managed_runtime_resources_directory, trusted_parents=True) as dst:
            if _mount_id(fd) != _mount_id(dst):
                raise ValueError("standby DB and account control need the same mount")
        os.fsync(fd)
        if os.path.lexists(pool / "available"):
            # The runtime may be concurrently consuming the immutable published directory.
            return "occupied"
        root = pool / "building"
        if os.path.lexists(root):
            raise UnknownOutcome("incomplete standby database; operator inspection required")
        os.mkdir(root, 0o700)
        os.fsync(fd)
        info = root.lstat()
        seed = Seed(
            fresh_attribution=cfg.fresh_attribution,
            claim=secrets.token_hex(12),
            pg_password=secrets.token_urlsafe(32),
            fingerprint=fp,
            device=info.st_dev,
            inode=info.st_ino,
        )
        write_document(root / "standby-db.json", seed.model_dump())
        blank = Blank(seed, root)
        # Fail closed even on an unlikely name collision: never bootstrap over another DB.
        dsn = _database(inv, blank, lambda: None, create_only=True)
        entries = _identities(dsn, blank, lambda: None)
        _notes_rule(dsn, blank, entries["extraction"]["token"], lambda: None)
        os.rename("building", "available", src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
        return "prepared"


def take(
    inv: HostInventory,
    root: Path,
    fresh: Plan,
    *,
    layout: MappedLayoutBackend | None,
    reserved_ports: set[int],
) -> Plan | None:
    """Under stock resources lock. Source is published in one rename; never adopt partial builds."""
    pool = _pool(inv, layout.resource_root if layout is not None else None)
    source = pool / "available"
    if not os.path.lexists(pool):
        return None
    require_private_settings_root(pool)
    claims = pool / "claims"
    receipt_path = claims / (fresh.subject + ".json")
    consumed = None
    if os.path.lexists(claims):
        require_private_settings_root(claims)
        consumed = read_document(receipt_path)
    if not os.path.lexists(source):
        if consumed is not None:
            raise UnknownOutcome("standby assignment has an uncertain move")
        return None
    require_private_settings_root(source)
    seed = _seed(source, fresh.fingerprint)
    if seed.fresh_attribution != fresh.fresh_attribution:
        raise UnknownOutcome("standby database attribution profile mismatch")
    binding = {
        "version": 1,
        "claim": seed.claim,
        "subject": fresh.subject,
        "fingerprint": fresh.fingerprint,
    }
    if consumed is not None and consumed != binding:
        raise UnknownOutcome("standby assignment has changed; never substitute another DB")
    prior = read_document(source / "plan.json")
    if prior is None:
        if consumed is not None:
            raise UnknownOutcome("standby assignment lost its plan")
        plan = fresh.model_copy(
            update={"claim": seed.claim, "pg_password": seed.pg_password, "standby_database": True}
        )
        # Bind to this *real* pending subject before moving any credential. If we
        # lose the outcome, the exact plan is retried; never recycle for another user.
        write_document(source / "plan.json", plan.model_dump(mode="json"))
    else:
        plan = Plan.model_validate(prior)
        if plan.subject != fresh.subject:
            if consumed is not None:
                raise UnknownOutcome("standby assignment subject conflict")
            return None
        if (
            plan.fresh_attribution != seed.fresh_attribution
            or not plan.standby_database
            or (plan.fingerprint, plan.claim, plan.pg_password)
            != (
                fresh.fingerprint,
                seed.claim,
                seed.pg_password,
            )
        ):
            raise UnknownOutcome("standby claim differs")
    if {plan.storage_port, plan.nats_port, plan.gateway_port} & reserved_ports:
        raise UnknownOutcome("standby claim port conflict")
    # A durable host-side assignment outlives a cross-directory rename with an
    # uncertain fsync outcome. A replacement reserve can never take its place.
    child_directory(pool, "claims")
    write_document(receipt_path, binding)
    with (
        _directory(pool, trusted_parents=True) as src,
        _directory(root.parent, trusted_parents=True) as dst,
    ):
        # POSIX rename may replace an EMPTY directory only. Control flock excludes
        # all other lane allocators. Both parents must be on the same filesystem.
        os.replace("available", root.name, src_dir_fd=src, dst_dir_fd=dst)
        os.fsync(dst)
        os.fsync(src)
    return plan


def verify_seed(lane) -> None:
    seed = _seed(lane.root, lane.plan.fingerprint)
    if (
        lane.plan.fresh_attribution != seed.fresh_attribution
        or not lane.plan.standby_database
        or (seed.claim, seed.pg_password)
        != (
            lane.plan.claim,
            lane.plan.pg_password,
        )
    ):
        raise UnknownOutcome("claimed database differs from standby source")
    # Complete uncertain move durability even when resuming after a crash.
    control = lane.root.parent
    pool = _standby_pool(control)
    if read_document(pool / "claims" / (lane.plan.subject + ".json")) != {
        "version": 1,
        "claim": seed.claim,
        "subject": lane.plan.subject,
        "fingerprint": seed.fingerprint,
    }:
        raise UnknownOutcome("standby database assignment receipt differs")
    with (
        _directory(control, trusted_parents=True) as dst,
        _directory(pool, trusted_parents=True) as src,
    ):
        os.fsync(dst)
        os.fsync(src)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fill", action="store_true", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--mapped-resource-root", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        for name in tuple(os.environ):
            if name.startswith("PG"):
                del os.environ[name]
        print(
            fill(HostConfig.model_validate(read_document(args.config)), args.mapped_resource_root)
        )
        return 0
    except Exception:
        print("standby database unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
