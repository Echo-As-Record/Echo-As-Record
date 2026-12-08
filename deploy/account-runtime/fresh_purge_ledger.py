"""Absence evidence for an already-pending subject whose control plan is missing.

A missing plan alone says nothing about a random PG role or orphaned Docker
object. Work only on a dedicated fully-accounted-for cluster/daemon with at
least one independently pinned peer or reserve. Unknown or transitional peers
block the empty-lane shortcut. This proof is read-only; never collect or delete
a resource by prefix. Scope: only identifiers created by the stock provisioner.
"""

from __future__ import annotations

from pathlib import Path

import provision_local as local
from ear_api.interaction_paths import require_private_settings_root
from fresh_purge_database import FreshDatabase
from fresh_purge_seed import FreshSeed
from provision_accounts import Lane, Plan, UnknownOutcome, _standby_pool, read_document
from standby_db import Blank, _seed


def _require(ok):
    if not ok:
        raise UnknownOutcome("pending lane absence is not fully evidenced")


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _catalog(conn):
    # Compare *both* sides, including renamed roles retaining their claim and
    # databases still owned by those roles. Never weakly filter by a subject.
    roles = conn.execute(
        "SELECT rolname FROM pg_roles WHERE starts_with(rolname::text,'ear_c32_') "
        "OR shobj_description(oid,'pg_authid') ~ '^[0-9a-f]{24}$'"
    ).fetchall()
    dbs = conn.execute(
        "SELECT datname FROM pg_database WHERE starts_with(datname::text,'ear_c32_') "
        "OR datdba IN (SELECT oid FROM pg_roles WHERE starts_with(rolname::text,'ear_c32_') "
        "OR shobj_description(oid,'pg_authid') ~ '^[0-9a-f]{24}$')"
    ).fetchall()
    return {r[0] for r in roles}, {d[0] for d in dbs}


def _docker_set(target, kind):
    prefix = {
        "container": ["ps", "-a", "--no-trunc"],
        "network": ["network", "ls", "--no-trunc"],
        "volume": ["volume", "ls"],
    }[kind]
    ident = ".Name" if kind == "volume" else ".ID"
    name = ".Names" if kind == "container" else ".Name"
    fmt = (
        "{{"
        + ident
        + "}}|{{"
        + name
        + '}}|{{.Label "ear.c32.claim"}}|{{.Label "ear.c32.topology"}}'
    )
    output = local._docker(*prefix, "--format", fmt, target=target)
    _require(output.returncode == 0)
    rows = output.stdout.splitlines()
    found = set()
    for row in rows:
        opaque, n, label, topology = row.split("|")
        if n.startswith("ear_c32_") or label or topology:
            item = (opaque, n, label, topology)
            _require(item not in found)
            found.add(item)
    return found


def verify_pending_ledger(inventory, physical, fp, guard, *, broker=None, database=None):
    """All C32 namespace resources must be explained by some OTHER complete plan."""
    guard()
    control = inventory.managed_runtime_resources_directory
    require_private_settings_root(control)
    _require(not _exists(control / physical))
    seed = FreshSeed(inventory)
    target = (
        broker._target() if broker is not None else local._broker_target(inventory.nats_docker_mode)
    )
    pg = database if database is not None else FreshDatabase(inventory)
    expected_pg = set()
    expected_brokers = set()
    expected_nets = set()
    claimed = {}
    with pg._connection() as conn:
        for root in control.iterdir():
            guard()
            require_private_settings_root(root)
            plan = Plan.model_validate(read_document(root / "plan.json"))
            _require(
                plan.subject == root.name
                and plan.fingerprint == fp
                and plan.name not in expected_pg
            )
            lane = Lane(plan, root)
            pg._inspect(conn, lane)
            if seed.capture(lane)["claim_receipt"] is not None:
                claimed[plan.subject] = plan.claim
            expected_pg.add(plan.name)
            current = read_document(root / "broker.json")
            network = read_document(root / "nats/network.json")
            if current is None or network is None:
                raise UnknownOutcome("peer broker is partial")
            _require(
                current == read_document(root / "nats/container.json")
                and set(current) == {"container_id"}
                and set(network) == {"network_id"}
            )
            cid = local._resource_id(current["container_id"])
            nid = local._resource_id(network["network_id"])
            c, n = local._octopus_names(lane)
            props = local._inspect(cid, target=target)
            if props is None:
                raise UnknownOutcome("peer broker is missing")
            local._verify_broker_container(
                props, inventory, lane, target, current, octopus=(c, n, nid)
            )
            local._verify_octopus_network(target, lane, n, nid, props)
            expected_brokers.add((cid, c, plan.claim, "octopus-rootless"))
            expected_nets.add((nid, n, plan.claim, "octopus-rootless"))
        pool = _standby_pool(control)
        if _exists(pool):
            require_private_settings_root(pool)
            _require(not _exists(pool / "building"))
            claims = pool / "claims"
            if _exists(claims):
                require_private_settings_root(claims)
                _require({p.name for p in claims.iterdir()} == {s + ".json" for s in claimed})
            available = pool / "available"
            if _exists(available):
                require_private_settings_root(available)
                blank = _seed(available, fp)
                _require(not _exists(available / "plan.json") and blank.name not in expected_pg)
                pg._inspect(conn, Blank(blank, available))
                expected_pg.add(blank.name)
        _require(
            bool(expected_pg)
            and _catalog(conn) == ({n + "_owner" for n in expected_pg}, expected_pg)
        )
    _require(
        _docker_set(target, "container") == expected_brokers
        and _docker_set(target, "network") == expected_nets
        and not _docker_set(target, "volume")
    )
    guard()
    _require(not _exists(control / physical))
