"""Real DB isolation and non-replayable single-claim tests; no models, brokers or host services."""

import os
import sys
from pathlib import Path
from time import perf_counter
from unittest.mock import Mock

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server as postgres_server

SCRIPTS = Path(__file__).resolve().parents[1] / "deploy/account-runtime"
sys.path.insert(0, str(SCRIPTS))
try:
    import provision_accounts as p
    import provision_local as local
    import standby_db as standby
    from test_provision_accounts import config
finally:
    sys.path.pop(0)


def cfg(tmp_path, postgres_server):
    fields = conninfo_to_dict(postgres_server)
    fields.pop("connect_timeout")
    return config(tmp_path, dsn=make_conninfo("", **fields)).model_copy(
        update={"standby_database": True}
    )


def plan(inv, name, layout=None, *, enabled=True):
    root = p.child_directory(inv.managed_runtime_resources_directory, name)
    with p._locked(root.parent):
        value = p._plan(root / "plan.json", name, inv, layout=layout, standby_database=enabled)
    return p.Lane(value, root)


@pytest.mark.parametrize("mapped", [False, True])
def test_actual_database_claim_and_replenish(tmp_path, postgres_server, mapped, record_property):
    config = cfg(tmp_path, postgres_server)
    inv = config.inventory
    assert inv is not None
    mapped_root = tmp_path / "mapped-private" if mapped else None
    if mapped_root:
        mapped_root.mkdir(mode=0o700)
    layout = Mock(resource_root=mapped_root) if mapped else None
    start = perf_counter()
    assert standby.fill(config, mapped_root) == "prepared"
    record_property("blank_fill_s", round(perf_counter() - start, 3))
    assert standby.fill(config, mapped_root) == "occupied"
    assert not list(inv.managed_runtime_resources_directory.iterdir())
    assert not list(inv.account_directory_file.parent.iterdir()) and not list(
        inv.managed_runtime_directory.iterdir()
    )
    if mapped:
        assert mapped_root is not None and not list(mapped_root.iterdir())
    start = perf_counter()
    lane = plan(inv, "new-alpha", layout)
    dsn, entries, rule = local._standby_resources(inv, lane, lambda: None)
    record_property("plan_and_verified_db_s", round(perf_counter() - start, 3))
    assert lane.plan.standby_database is True
    assert plan(inv, "new-alpha", layout).plan == lane.plan
    assert len(entries) == 4 and rule
    assert standby.fill(config, mapped_root) == "prepared"
    other = plan(inv, "new-beta", layout)
    dsn2, entries2, rule2 = local._standby_resources(inv, other, lambda: None)
    assert lane.plan.claim != other.plan.claim and dsn != dsn2 and rule != rule2
    assert {v["token"] for v in entries.values()}.isdisjoint(v["token"] for v in entries2.values())
    for left, right in [(dsn, dsn2), (dsn2, dsn)]:
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(make_conninfo(left, dbname=conninfo_to_dict(right)["dbname"]))
    # A fresh request on an empty reserve follows normal setup. No synthetic usernames.
    empty = plan(inv, "cold", layout)
    cold_plan = p.read_document(empty.root / "plan.json")
    assert empty.plan.standby_database is None
    assert cold_plan is not None and "standby_database" not in cold_plan
    # An ACL edit on the server is not overridden or inferred safe from a disk receipt.
    with psycopg.connect(local.admin_dsn(inv), autocommit=True) as conn:
        conn.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(lane.plan.name), sql.Identifier(other.plan.name + "_owner")
            )
        )
    with pytest.raises(p.UnknownOutcome):
        local._standby_resources(inv, lane, lambda: None)


def test_failed_move_pins_subject_and_partial_fill_cannot_reissue(
    tmp_path, postgres_server, monkeypatch
):
    config = cfg(tmp_path, postgres_server)
    inv = config.inventory
    assert inv is not None
    assert standby.fill(config) == "prepared"
    replace = os.replace

    def reject(old, new, **kwargs):
        if old == "available":
            raise OSError("synthetic move failure")
        return replace(old, new, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", reject)
        with pytest.raises(OSError):
            plan(inv, "alpha")
    claimed = p.Plan.model_validate(
        p.read_document(standby._pool(inv, None) / "available" / "plan.json")
    )
    with pytest.raises(p.UnknownOutcome, match="unresolved"):
        plan(inv, "alpha", enabled=False)
    # If the move is uncertain, even an apparent stock shortage cannot silently
    # send the bound account through cold creation.
    available = standby._pool(inv, None) / "available"
    exists = os.path.lexists
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "lexists", lambda path: False if path == available else exists(path))
        with pytest.raises(p.UnknownOutcome, match="uncertain"):
            plan(inv, "alpha")
    assert plan(inv, "beta").plan.claim != claimed.claim
    lane = plan(inv, "alpha")
    assert lane.plan == claimed
    local._standby_resources(inv, lane, lambda: None)
    with monkeypatch.context() as patch:
        issuance = Mock(side_effect=p.UnknownOutcome("synthetic lost issuance"))
        patch.setattr(local, "_identities", issuance)
        with pytest.raises(p.UnknownOutcome):
            standby.fill(config)
        with pytest.raises(p.UnknownOutcome, match="incomplete"):
            standby.fill(config)
        issuance.assert_called_once()
    assert plan(inv, "gamma").plan.standby_database is None


def test_disabled_fill_never_creates_resource(tmp_path):
    c = config(tmp_path)
    with pytest.raises(ValueError, match="disabled"):
        standby.fill(c)
    assert c.inventory is not None
    assert not standby._pool(c.inventory, None).exists()
