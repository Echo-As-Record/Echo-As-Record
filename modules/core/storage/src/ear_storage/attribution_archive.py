"""Offline, projection-only transfer of a frozen attribution-only account archive.

V1 deliberately refuses downstream business data, extended registries, in-flight
work and unknown credential layouts. It never edits or resumes the old database.
Keep the entire source (including old journal, outbox and immutable history).
An operator must keep the source fenced and point the account at ONE destination.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ear_contracts import SemanticRecord, SystemRecord
from ear_storage_client.engine import canonical_json
from ear_storage_client.worker_transactions import CommitJournal
from psycopg import sql

from ear_storage.attribution_profile import derived_id as _derived
from ear_storage.auth import token_digest
from ear_storage.core_deployment import _profile, core_identity_policies
from ear_storage.schema import connection, one, table, writer

LANES = {
    "voiceprint": ("person", "recording_attribution"),
    "gps_point": ("place", "location_attribution"),
}
RAW = {
    "audio_ref",
    "transcript_segment",
    "local_speaker",
    "voiceprint",
    "ambient_sound",
    "gps_point",
    "gps_geocode",
    "phone_info",
    "feedback",
}
SYSTEM = {"attribution_completion", "attribution_state", "attribution_feedback_result"}
LIMIT = 100_000


class ArchiveRefused(ValueError):
    """Refuse before activation; never expose private record contents in reports."""


def require(
    condition: object, reason: str = "unsupported_archive_or_inconsistent_evidence"
) -> None:
    if not condition:
        raise ArchiveRefused(reason)


def _rows(c, select, args=()):
    # Bounded server-side cursor: no fetchall() of arbitrary private payloads.
    with c.cursor(name="ear_archive_scan") as cur:
        cur.execute(select, args)
        columns = [d.name for d in cur.description]
        for idx, row in enumerate(cur):
            require(idx < LIMIT)
            yield dict(zip(columns, row, strict=True))


def _insert(c, name, data):
    c.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            name,
            sql.SQL(",").join(map(sql.Identifier, data)),
            sql.SQL(",").join(sql.Placeholder() for _ in data),
        ),
        list(data.values()),
    )


def _table(name):
    return sql.Identifier("storage", name)


def _empty(c, name):
    return c.execute(sql.SQL("SELECT 1 FROM {} LIMIT 1").format(_table(name))).fetchone() is None


def _check_queues(c):
    # Every broker outbox entry must be delivered, and no retry/dead/unacknowledged
    # delivery can be discarded. Broker admission itself must be stopped offline.
    require(
        not c.execute("SELECT 1 FROM storage.outbox WHERE delivered_at IS NULL LIMIT 1").fetchone()
    )
    require(
        not c.execute(
            "SELECT 1 FROM storage.consumer_deliveries WHERE state<>'acked' OR ack_pending LIMIT 1"
        ).fetchone()
    )
    require(
        not c.execute(
            "SELECT 1 FROM storage.consumers WHERE module <> 'attribution' LIMIT 1"
        ).fetchone()
    )
    for name in ("history_jobs", "management_tasks", "snapshot_leases"):
        require(_empty(c, name))
    # Reject ALL nonempty unfamiliar storage tables (including optional intake
    # receipts, history/management/recovery control planes and future revisions).
    # Do not infer completion because an extension's table was not on a denylist.
    supported = {
        "attribution_source_fence_v1",
        "publishers",
        "modules",
        "relay_state",
        "consumer_type_cursors",
        "identity",
        "consumers",
        "dependency_edges",
        "request_completions",
        "type_revisions",
        "published",
        "processed",
        "consumer_receipts",
        "registry",
        "consumer_identities",
        "meta",
        "principals",
        "type_grants",
        "idempotency",
        "dependency_sets",
        "outbox",
        "consumer_deliveries",
        "consumer_generations",
    }
    for (name,) in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='storage'"):
        if name not in supported:
            require(_empty(c, name), "unsupported_nonempty_storage_table")
    require(
        not c.execute(
            "SELECT 1 FROM storage.processed WHERE consumer<>'attribution' LIMIT 1"
        ).fetchone(),
        "other_consumer_progress_not_migratable",
    )
    require(
        not c.execute(
            "SELECT 1 FROM storage.outbox o WHERE "
            "o.event_text::jsonb->>'target_type'='attribution' AND NOT EXISTS (SELECT 1 FROM "
            "storage.request_completions x WHERE x.event_id=o.event_id) LIMIT 1"
        ).fetchone()
    )


def _identity(c, id):
    result = c.execute("SELECT data_type FROM storage.identity WHERE id=%s", (id,)).fetchone()
    require(result)
    return result[0]


def _classify(c, id, dtype, owner):
    if dtype in RAW:
        require(owner == ("api" if dtype == "feedback" else "adapter"))
        return dtype, owner
    require(owner == "attribution", "unsupported_downstream_or_extended_data")
    if dtype in SYSTEM:
        return dtype, owner
    if dtype in ("person", "place"):
        return dtype, "recording_attribution" if dtype == "person" else "location_attribution"
    require(dtype == "attribution", "unsupported_downstream_or_extended_data")
    rows = c.execute(
        sql.SQL(
            "SELECT DISTINCT payload_text::jsonb->>'subject_id', "
            "payload_text::jsonb->>'target_type' FROM {} WHERE id=%s LIMIT 2"
        ).format(table(owner, "versions")),
        (id,),
    ).fetchall()
    require(len(rows) == 1)
    subject, kind = rows[0]
    raw_kind = _identity(c, subject)
    require(raw_kind in LANES and LANES[raw_kind][0] == kind)
    return kind + "_attribution", LANES[raw_kind][1]


def _check_complete(c):
    # Validate every legacy input and command (not just deliveries already fetched).
    for row in _rows(
        c,
        "SELECT id,data_type FROM storage.identity WHERE data_type IN "
        "('gps_point','voiceprint','feedback')",
    ):
        id, dtype = row["id"], row["data_type"]
        if dtype == "feedback":
            feedback = c.execute(
                sql.SQL("SELECT payload_text FROM {} WHERE id=%s").format(
                    table("api", "raw_records")
                ),
                (id,),
            ).fetchone()
            require(feedback and json.loads(feedback[0]).get("module") == "attribution")
            receipt = _derived("feedback_result:v1", id)
            saved = c.execute(
                sql.SQL("SELECT payload_text FROM {} WHERE id=%s ORDER BY seq DESC LIMIT 1").format(
                    table("attribution", "system_records")
                ),
                (receipt,),
            ).fetchone()
            require(
                saved
                and json.loads(saved[0]).get("feedback_id") == id
                and json.loads(saved[0]).get("status") in ("succeeded", "rejected")
            )
        else:
            rows = c.execute(
                sql.SQL(
                    "SELECT r.id FROM {} r JOIN storage.identity i ON i.id=r.id AND "
                    "i.current_seq=r.seq WHERE r.data_type='attribution' AND NOT "
                    "r.superseded AND r.payload_text::jsonb->>'subject_id'=%s LIMIT 2"
                ).format(table("attribution", "versions")),
                (id,),
            ).fetchall()
            require(len(rows) == 1)
        require(
            c.execute(
                "SELECT 1 FROM storage.outbox o JOIN storage.processed p ON "
                "p.event_id=o.event_id AND p.consumer='attribution' WHERE "
                "o.event_text::jsonb->>'data_id'=%s AND "
                "o.event_text::jsonb->>'operation'='created'",
                (id,),
            ).fetchone()
        )


def _copy_business(src, dst, mapped):
    counts = Counter()
    for item in _rows(src, "SELECT * FROM storage.identity ORDER BY id"):
        id, dtype, owner = item["id"], item["data_type"], item["module"]
        new_type, new_owner = _classify(src, id, dtype, owner)
        mapped[id] = (new_type, new_owner)
        _insert(dst, _table("identity"), dict(item, data_type=new_type, module=new_owner))
        counts[dtype] += 1
    for src_owner, table_name in [
        ("adapter", "raw_records"),
        ("api", "raw_records"),
        ("attribution", "versions"),
        ("attribution", "system_records"),
    ]:
        for row in _rows(
            src, sql.SQL("SELECT * FROM {} ORDER BY id,seq").format(table(src_owner, table_name))
        ):
            dtype, owner = mapped[row["id"]]
            if table_name == "versions":
                old = SemanticRecord.model_validate_json(row["record_text"])
                require(
                    old.id == row["id"]
                    and old.version == row["seq"]
                    and old.writer == src_owner
                    and old.data_type == row["data_type"]
                )
                if old.data_type == "attribution":
                    target = old.payload["target_id"]
                    raw = old.payload["subject_id"]
                    raw_kind = mapped[raw][0]
                    require(
                        raw_kind in LANES
                        and mapped[target][0] == LANES[raw_kind][0]
                        and old.payload.get("subject_type", raw_kind) == raw_kind
                    )
                    # Absent legacy protection is retained as unknown, never turned off.
                    require(
                        old.payload.get("user_protected") is None
                        or type(old.payload["user_protected"]) is bool
                    )
                else:
                    refs = old.payload.get("references", [])
                    require(
                        isinstance(refs, list)
                        and all(
                            mapped[ref][0] == ("voiceprint" if dtype == "person" else "gps_point")
                            for ref in refs
                        )
                    )
                # Preserve all extended data; the destination projection changes only
                # declared data type and owner. Historical source bytes are untouched.
                data = json.loads(row["record_text"])
                data.update(data_type=dtype, writer=owner)
                row = dict(row, data_type=dtype, record_text=canonical_json(data))
            _insert(dst, table(owner, table_name), row)
    return counts


def _copy_graph(src, dst, mapped):
    for item in _rows(src, "SELECT * FROM storage.dependency_sets"):
        id = item["dependent_id"]
        dtype, owner = mapped[id]
        require(item["dependent_type"] == "attribution" and item["registered_by"] == "attribution")
        _insert(
            dst, _table("dependency_sets"), dict(item, dependent_type=dtype, registered_by=owner)
        )
    for item in _rows(src, "SELECT * FROM storage.dependency_edges"):
        data = json.loads(item["record_text"])
        d, t = data["dependent"], data["depends_on"]
        require(
            d["id"] == item["dependent_id"]
            and t["id"] == item["target_id"]
            and d["data_type"] == "attribution"
            and data["registered_by"] == "attribution"
        )
        dtype, owner = mapped[d["id"]]
        target_type = mapped[t["id"]][0]
        # A legacy combined snapshot must not introduce a cross-domain dependency.
        require(
            target_type
            in (
                {"voiceprint", "person"}
                if dtype == "person_attribution"
                else {"gps_point", "place"}
            )
        )
        require(t["data_type"] == target_type)
        d["data_type"] = dtype
        data["registered_by"] = owner
        _insert(dst, _table("dependency_edges"), dict(item, record_text=canonical_json(data)))


def _seed_fences(src, dst, counts, commit):
    if not counts["attribution_state"]:
        require(not (counts["person"] or counts["place"] or counts["attribution"]))
        return
    state_id = _derived("state:v1", "019a7100-0000-7000-8000-000000000000")
    versions = src.execute(
        sql.SQL("SELECT record_text FROM {} WHERE id=%s ORDER BY seq DESC LIMIT 1").format(
            table("attribution", "system_records")
        ),
        (state_id,),
    ).fetchone()
    require(counts["attribution_state"] == 1 and versions)
    state = SystemRecord.model_validate_json(versions[0])
    p = state.payload
    require(
        p.get("schema_version") == 1
        and type(p.get("reference_revision")) is int
        and p["reference_revision"] >= 0
        and type(p.get("next_person_number")) is int
        and p["next_person_number"] >= 1
    )
    unknown = src.execute(
        sql.SQL(
            "SELECT v.payload_text FROM {} v JOIN storage.identity i ON i.id=v.id AND "
            "v.seq=i.current_seq WHERE v.id=%s AND v.data_type='place' AND NOT v.superseded"
        ).format(table("attribution", "versions")),
        (p["unknown_place_id"],),
    ).fetchone()
    require(
        unknown
        and json.loads(unknown[0]).get("is_unknown") is True
        and json.loads(unknown[0]).get("references") == []
    )
    for kind, owner in LANES.values():
        dtype = owner + "_state"
        id = _derived(owner + ":state:v1", "019a7100-0000-7000-8000-000000000000")
        payload = dict(p)
        if kind == "person":
            del payload["unknown_place_id"]
        else:
            del payload["next_person_number"]
        record = state.model_copy(
            update=dict(id=id, writer=owner, data_type=dtype, revision=1, payload=payload)
        )
        _insert(
            dst,
            _table("identity"),
            dict(id=id, module=owner, data_type=dtype, kind="system_record", current_seq=1),
        )
        _insert(
            dst,
            table(owner, "system_records"),
            dict(
                id=id,
                seq=1,
                data_type=dtype,
                record_text=canonical_json(record.model_dump(mode="json")),
                payload_text=canonical_json(payload),
                commit_seq=commit,
            ),
        )


@contextmanager
def _exclusive_source_and_target(source, target):
    with connection(source) as src, connection(target) as dst:

        def identity(c):
            return c.execute(
                "SELECT system_identifier,current_database() FROM pg_control_system()"
            ).fetchone()

        require(identity(src) != identity(dst))
        src.execute("SET lock_timeout = '5s'")
        dst.execute("SET lock_timeout = '5s'")
        with writer(src), writer(dst):
            yield src, dst


def _db_identity(c):
    return list(
        c.execute(
            "SELECT system_identifier::text,current_database(),(SELECT oid::text FROM "
            "pg_database WHERE datname=current_database()) FROM pg_control_system()"
        ).fetchone()
    )


def _fingerprint(value) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _offline(c) -> None:
    # Reject an already-serving account, including idle API/worker sessions.
    require(
        not c.execute(
            "SELECT 1 FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid<>pg_backend_pid() AND backend_type='client backend' LIMIT 1"
        ).fetchone()
    )


def _target_credentials(c, staged):
    policies = core_identity_policies(split=True)
    by_owner = {p.module: p for p in policies.values()}
    rows = c.execute(
        "SELECT module,id,active,admin,credential_epoch,token_hash FROM storage.principals "
        "ORDER BY module,id"
    ).fetchall()
    require(len(rows) == len(by_owner) and {r[0] for r in rows} == set(by_owner))
    for owner, id, active, admin, epoch, digest in rows:
        require(active is (not staged) and not admin and epoch == 0 and isinstance(digest, str))
        p = by_owner[owner]
        require(
            set(
                c.execute(
                    "SELECT data_type,can_subscribe FROM storage.type_grants WHERE principal_id=%s",
                    (id,),
                )
            )
            == {(t, t in p.subscriptions) for t in p.reads}
        )
        require(
            set(
                c.execute(
                    "SELECT name FROM storage.consumer_identities WHERE principal_id=%s", (id,)
                )
            )
            == {(n,) for n in p.consumers}
        )
    # No hashes or tokens leave the process. Bind both the actual DB and exact issuance.
    return _fingerprint([_db_identity(c), [(m, i, h) for m, i, _, _, _, h in rows]])


def _stage(c, source_key, target_key):
    c.execute(
        "CREATE TABLE storage.attribution_destination_v1(singleton boolean PRIMARY KEY "
        "CHECK(singleton), source_key text NOT NULL,target_key text NOT NULL)"
    )
    c.execute(
        "INSERT INTO storage.attribution_destination_v1 VALUES(true,%s,%s)",
        (source_key, target_key),
    )
    c.execute("UPDATE storage.principals SET active=false")
    c.execute(
        "ALTER TABLE storage.principals ADD CONSTRAINT attribution_destination_staged_v1 "
        "CHECK(NOT active)"
    )


def _fence(src, target_id, digest, commit):
    # The active=false constraint also fences old binaries and future credentials.
    # Do not drop it to roll back: restore the operator's pre-handoff backup.
    src.execute(
        "CREATE TABLE storage.attribution_source_fence_v1(singleton boolean PRIMARY KEY "
        "CHECK(singleton), target text NOT NULL, retired_digest text NOT NULL, seq bigint "
        "NOT NULL)"
    )
    src.execute(
        "INSERT INTO storage.attribution_source_fence_v1 VALUES(true,%s,%s,%s)",
        (canonical_json(target_id), digest, commit),
    )
    src.execute(
        "UPDATE storage.principals SET "
        "active=false,token_hash=NULL,credential_epoch=credential_epoch+1 WHERE active OR "
        "token_hash IS NOT NULL"
    )
    src.execute(
        "ALTER TABLE storage.principals ADD CONSTRAINT attribution_archive_frozen_v1 "
        "CHECK(NOT active AND token_hash IS NULL)"
    )


def import_frozen_archive(
    source: str,
    target: str,
    *,
    retired_token: str,
    journal_directory: Path,
    journal_namespace: str,
    action: str = "check",
    confirm_source: str | None = None,
    confirm_target: str | None = None,
    backup_verified: bool = False,
) -> dict[str, Any]:
    """Private deployment CLI holds the original state and drained journal locks.

    check replays a projection in a rolled-back destination transaction; freeze
    repeats that rehearsal then irrevocably fences the source to this destination;
    apply imports exactly that frozen source. No distributed commit is required.
    """
    require(action in {"check", "freeze", "apply"})
    with (
        CommitJournal.hold_drained(
            journal_directory, namespace=journal_namespace
        ) as validate_journal,
        _exclusive_source_and_target(source, target) as (src, dst),
    ):
        _profile(src)
        _profile(dst, split=True)
        digest = token_digest(retired_token)
        _offline(src)
        _offline(dst)
        require(_empty(dst, "module_lifecycle"))
        staged = one(dst, "SELECT to_regclass('storage.attribution_destination_v1') IS NOT NULL")[0]
        target_id = _target_credentials(dst, staged)
        source_id = _fingerprint([_db_identity(src), digest])
        if action != "check":
            require(
                confirm_source == source_id and confirm_target == target_id,
                "source_or_target_binding_not_confirmed",
            )
        if action == "freeze":
            require(backup_verified is True, "verified_backup_not_confirmed")
        if action == "apply":
            require(staged)
        if staged:
            require(
                dst.execute(
                    "SELECT source_key,target_key FROM storage.attribution_destination_v1"
                ).fetchall()
                == [(source_id, target_id)]
            )
        seq = one(src, "SELECT commit_seq FROM storage.meta")[0]
        fenced = one(src, "SELECT to_regclass('storage.attribution_source_fence_v1') IS NOT NULL")[
            0
        ]
        if fenced:
            require(
                src.execute(
                    "SELECT target,retired_digest,seq FROM storage.attribution_source_fence_v1"
                ).fetchall()
                == [(canonical_json(target_id), digest, seq)]
            )
            require(
                not src.execute(
                    "SELECT 1 FROM storage.principals WHERE active OR token_hash IS NOT NULL "
                    "LIMIT 1"
                ).fetchone()
            )
        else:
            require(action != "apply", "source_not_fenced")
            require(
                src.execute(
                    "SELECT module FROM storage.principals WHERE token_hash=%s AND active",
                    (digest,),
                ).fetchall()
                == [("attribution",)]
            )
        require(
            src.execute(
                "SELECT count(*) FROM storage.principals WHERE module='attribution'"
            ).fetchone()
            == (1,)
        )
        require(dst.execute("SELECT commit_seq FROM storage.meta").fetchall() == [(0,)])
        for name in (
            "identity",
            "outbox",
            "consumers",
            "processed",
            "published",
            "request_completions",
            "snapshot_leases",
            "idempotency",
        ):
            require(_empty(dst, name))
        _check_queues(src)
        _check_complete(src)
        # A failed or check-only rehearsal cannot leak partial identities or grants.
        with dst.transaction(force_rollback=action != "apply"):
            mapped = {}
            counts = _copy_business(src, dst, mapped)
            _copy_graph(src, dst, mapped)
            commit = seq + 1
            _seed_fences(src, dst, counts, commit)
            for name in ("outbox", "published", "request_completions", "processed"):
                for row in _rows(src, sql.SQL("SELECT * FROM {}").format(_table(name))):
                    _insert(dst, _table(name), row)
            for row in _rows(src, "SELECT * FROM storage.type_revisions"):
                dst.execute(
                    "UPDATE storage.type_revisions SET revision=%s WHERE data_type=%s",
                    (row["revision"], row["data_type"]),
                )
            for kind, owner in LANES.values():
                dst.execute(
                    "UPDATE storage.type_revisions SET revision=%s WHERE data_type=ANY(%s)",
                    (commit, [kind + "_attribution", owner + "_state"]),
                )
            dst.execute("UPDATE storage.meta SET commit_seq=%s WHERE singleton", (commit,))
        validate_journal()
        if action == "freeze" and not staged:
            _stage(dst, source_id, target_id)
        if action == "apply":
            require(fenced and staged)
            dst.execute(
                "ALTER TABLE storage.principals DROP CONSTRAINT attribution_destination_staged_v1"
            )
            dst.execute("UPDATE storage.principals SET active=true")
            require(_target_credentials(dst, False) == target_id)
        if action == "freeze" and not fenced:
            _fence(src, target_id, digest, seq)
        validate_journal()
        return {
            "codec": 1,
            "source_binding": source_id,
            "target_binding": target_id,
            "objects": sum(counts.values()),
            "source_commit": seq,
            "target_commit": commit,
            "action": action,
        }
