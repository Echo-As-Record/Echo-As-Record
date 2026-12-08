"""Purge only the exact, previously captured fresh C32 PostgreSQL role/database.

No FORCE, session termination, DROP OWNED or CASCADE. The inventory owner must
exclude concurrent cluster/role administration (as during ordinary provisioning).
The claim, OIDs, ACLs and cluster identity are re-proved on every retry.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager

import provision_local as local
import psycopg
from provision_accounts import HostInventory, Lane, UnknownOutcome, read_document
from psycopg import sql


def _require(ok) -> None:
    if not ok:
        raise UnknownOutcome("fresh database ownership or drain not proven")


class FreshDatabase:
    def __init__(self, inventory: HostInventory, *, cluster=None):
        self.inventory = inventory
        self.cluster = cluster

    @contextmanager
    def _connection(self):
        with psycopg.connect(
            local.admin_dsn(self.inventory),
            autocommit=True,
            options="-c lock_timeout=3000 -c statement_timeout=15000 -c search_path=pg_catalog",
        ) as conn:
            if self.cluster is not None:
                _require(
                    conn.execute(
                        "SELECT system_identifier::text FROM pg_control_system()"
                    ).fetchone()
                    == (self.cluster,)
                )
            yield conn

    @staticmethod
    def _inspect(conn, lane, proof=None):
        name = lane.plan.name
        role = name + "_owner"
        cluster = conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
        _require(cluster is not None)
        principals = conn.execute(
            "SELECT oid::bigint, shobj_description(oid, 'pg_authid'), rolcanlogin, rolinherit, "
            "rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
            "EXISTS (SELECT 1 FROM pg_auth_members WHERE member=r.oid OR roleid=r.oid "
            "OR grantor=r.oid) FROM pg_roles r WHERE rolname=%s",
            (role,),
        ).fetchone()
        database = conn.execute(
            "SELECT oid::bigint, datdba::bigint, datistemplate, datallowconn, NOT EXISTS "
            "(SELECT 1 FROM aclexplode(coalesce(datacl, acldefault('d',datdba))) a "
            "WHERE a.grantee<>datdba OR a.grantor<>datdba) FROM pg_database WHERE datname=%s",
            (name,),
        ).fetchone()
        if proof is None:
            receipt = read_document(lane.root / "database.json")
            # Older complete FRESH plans lack 'profile'; role claim/OID, DB owner,
            # private ACL, original cluster and dedicated principal remain mandatory.
            legacy = {"database": name, "role": role}
            _require(receipt in (legacy, {**legacy, "profile": "mvp-core-split-v1"}))
            _require(
                read_document(lane.root / "postgres-cluster.json")
                == {"system_identifier": cluster[0]}
            )
            if principals is None or database is None or database[3] is not True:
                raise UnknownOutcome("fresh database missing or unavailable")
            proof = {"cluster": cluster[0], "role_oid": principals[0], "db_oid": database[0]}
        _require(cluster == (proof["cluster"],))
        if principals is not None:
            _require(
                principals
                == (
                    proof["role_oid"],
                    lane.plan.claim,
                    True,  # LOGIN
                    False,  # INHERIT
                    False,  # SUPERUSER
                    False,  # CREATEDB
                    False,  # CREATEROLE
                    False,  # REPLICATION
                    False,  # BYPASSRLS
                    False,  # role memberships in either direction
                )
            )
            _require(
                conn.execute(
                    "SELECT NOT EXISTS(SELECT 1 FROM pg_shdepend "
                    "WHERE refclassid='pg_authid'::regclass "
                    "AND refobjid=%s AND NOT (dbid=%s OR (dbid=0 "
                    "AND classid='pg_database'::regclass "
                    "AND objid=%s))) AND NOT EXISTS(SELECT 1 FROM pg_stat_activity "
                    "WHERE usesysid=%s "
                    "AND datid IS DISTINCT FROM %s)",
                    (
                        proof["role_oid"],
                        proof["db_oid"],
                        proof["db_oid"],
                        proof["role_oid"],
                        proof["db_oid"],
                    ),
                ).fetchone()
                == (True,)
            )
        if database is not None:
            _require(
                principals is not None
                and database[:3] == (proof["db_oid"], proof["role_oid"], False)
                and database[4] is True
            )
            _require(
                conn.execute(
                    "SELECT NOT EXISTS (SELECT 1 FROM pg_prepared_xacts WHERE database=%s) "
                    "AND NOT EXISTS (SELECT 1 FROM pg_replication_slots WHERE datoid=%s) "
                    "AND NOT EXISTS (SELECT 1 FROM pg_subscription WHERE subdbid=%s) "
                    # No normal (non-bootstrap) third-party role may own or hold
                    # grants on an object in the database we are about to drop.
                    "AND NOT EXISTS (SELECT 1 FROM pg_shdepend WHERE dbid=%s "
                    "AND refclassid='pg_authid'::regclass AND refobjid>=16384 AND refobjid<>%s) "
                    "AND NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datid=%s AND usesysid "
                    "IS NOT NULL AND usesysid<>%s)",
                    (
                        name,
                        proof["db_oid"],
                        proof["db_oid"],
                        proof["db_oid"],
                        proof["role_oid"],
                        proof["db_oid"],
                        proof["role_oid"],
                    ),
                ).fetchone()
                == (True,)
            )
        # Disappearance by name alone is not absence: detect renaming by OID.
        for catalog, oid, expected in (
            ("pg_database", proof["db_oid"], database),
            ("pg_roles", proof["role_oid"], principals),
        ):
            row = conn.execute(
                sql.SQL("SELECT 1 FROM {} WHERE oid=%s").format(sql.Identifier(catalog)), (oid,)
            ).fetchone()
            _require((row is None) == (expected is None))
        return proof, principals is not None, database is not None

    def capture(self, lane: Lane) -> dict:
        with self._connection() as conn:
            return self._inspect(conn, lane)[0]

    def remove(self, lane: Lane, proof: dict, guard: Callable[[], None]) -> None:
        db = sql.Identifier(lane.plan.name)
        role = sql.Identifier(lane.plan.name + "_owner")
        with self._connection() as conn:
            guard()
            if self._inspect(conn, lane, proof)[2]:
                guard()
                conn.execute(sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(db))
                _require(
                    conn.execute(
                        "SELECT 1 FROM pg_stat_activity WHERE datid=%s LIMIT 1", (proof["db_oid"],)
                    ).fetchone()
                    is None
                )
                guard()
                _require(self._inspect(conn, lane, proof)[2])
                conn.execute(sql.SQL("DROP DATABASE {}").format(db))
            guard()
            _, has_role, has_db = self._inspect(conn, lane, proof)
            _require(not has_db)
            if has_role:
                guard()
                conn.execute(sql.SQL("DROP ROLE {}").format(role))
            _require(self._inspect(conn, lane, proof)[1:] == (False, False))

    def absent(self, lane: Lane, proof: dict) -> bool:
        with self._connection() as conn:
            return self._inspect(conn, lane, proof)[1:] == (False, False)
