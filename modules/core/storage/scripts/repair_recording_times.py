#!/usr/bin/env python3
"""Generate SQL for a scoped, reversible repair of legacy recording time metadata.

Feed the generated SQL to psql -X -v ON_ERROR_STOP=1 as a trusted Storage
administrator. Keep input/generated SQL private. Pause writers before apply
or revert. 'check' is read-only with respect to persistent tables.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from ear_storage.schema import WRITER_GATE

Mode = Literal["check", "apply", "revert"]
_CAPTURE_TYPES = {"audio_ref", "local_speaker", "transcript_segment"}
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_SCOPE = re.compile(r"[a-z0-9][a-z0-9-]{0,110}")
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
_LIMIT = 2 * 1024 * 1024
_IMPORT_SCOPE = "1125_range_verified_transcript"


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate manifest key")
    return obj


def _stamp(value: object) -> datetime:
    if not isinstance(value, str) or not _UTC.fullmatch(value):
        raise ValueError("invalid UTC timestamp")
    return datetime.fromisoformat(value).astimezone(UTC)


def _wire(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def generate_sql(raw: bytes, expected_sha256: str, *, mode: Mode) -> str:
    """Return one checked transaction; never infer a cohort from a date range."""
    if len(raw) > _LIMIT or hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("manifest digest or size mismatch")
    obj = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(obj, dict) or set(obj) != {
        "schema",
        "correction_id",
        "offset_seconds",
        "records",
    }:
        raise ValueError("invalid manifest envelope")
    scope, seconds, parts = obj["correction_id"], obj["offset_seconds"], obj["records"]
    if (
        type(obj["schema"]) is not int
        or obj["schema"] != 1
        or not isinstance(scope, str)
        or not _SCOPE.fullmatch(scope)
        or type(seconds) is not int
        or not 0 < abs(seconds) <= 86400
        or not isinstance(parts, dict)
        or parts.keys() != _CAPTURE_TYPES
        or mode not in {"check", "apply", "revert"}
    ):
        raise ValueError("invalid manifest contract")
    delta = timedelta(seconds=seconds)
    values: list[str] = []
    seen: set[str] = set()
    for kind in sorted(_CAPTURE_TYPES):
        entries = parts[kind]
        if not isinstance(entries, list) or not entries:
            raise ValueError("empty or invalid manifest group")
        for entry in entries:
            if not isinstance(entry, list) or len(entry) != 3:
                raise ValueError("invalid manifest row")
            identifier, start, end = entry
            if (
                not isinstance(identifier, str)
                or not _UUID.fullmatch(identifier)
                or identifier in seen
            ):
                raise ValueError("invalid or repeated recording identity")
            seen.add(identifier)
            a, b = _stamp(start), _stamp(end)
            if a > b:
                raise ValueError("reversed event bounds")
            times = [_wire(a), _wire(b), _wire(a + delta), _wire(b + delta)]
            # Both identifiers and serialized instants are restricted to ASCII literals above.
            values.append("(" + ",".join(f"'{part}'" for part in [identifier, kind, *times]) + ")")
    if len(values) > 20_000:
        raise ValueError("too many recording records")
    migration = ",\n".join(values)
    previous, following = ("new", "old") if mode == "revert" else ("old", "new")
    check = """\n    IF matched_old + matched_new <> expected
        OR (matched_old > 0 AND matched_new > 0) THEN
        RAISE EXCEPTION 'recording times differ from the supplied cohort';
    END IF;"""
    if mode != "check":
        check += _apply_body(previous, following)
    else:
        check += (
            "\n    RAISE NOTICE 'cohort verified: % original / % corrected',"
            " matched_old, matched_new;"
        )
    writer_lock = "" if mode == "check" else f"SELECT pg_advisory_xact_lock({WRITER_GATE});\n"
    return f"""\
BEGIN ISOLATION LEVEL {"REPEATABLE READ" if mode == "check" else "READ COMMITTED"};
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='5s';
SET LOCAL TIME ZONE 'UTC';
{writer_lock}CREATE TEMP TABLE repair_scope (
    id text PRIMARY KEY, dtype text NOT NULL,
    old_start timestamptz NOT NULL, old_end timestamptz NOT NULL,
    new_start timestamptz NOT NULL, new_end timestamptz NOT NULL
) ON COMMIT DROP;
INSERT INTO repair_scope VALUES
{migration};
DO $repair$
DECLARE
    expected bigint;
    matched_old bigint;
    matched_new bigint;
    changed bigint;
BEGIN
    SELECT count(*) INTO expected FROM repair_scope;
    IF (SELECT count(*) FROM repair_scope s
        JOIN storage.identity i ON i.id=s.id AND i.module='adapter'
          AND i.data_type=s.dtype AND i.kind='raw_record' AND i.current_seq=1
        JOIN ear_m_adapter.raw_records r ON r.id=i.id AND r.seq=1 AND r.data_type=s.dtype
        WHERE NOT r.superseded
          AND r.record_text::jsonb->>'id'=r.id
          AND r.record_text::jsonb->>'data_type'=r.data_type
          AND r.record_text::jsonb->'version'='1'::jsonb
          AND r.record_text::jsonb->'payload'=r.payload_text::jsonb
          AND (r.record_text::jsonb->>'event_start')::timestamptz=r.event_start
          AND (r.record_text::jsonb->>'event_end')::timestamptz=r.event_end
          AND (CASE WHEN s.dtype='audio_ref' THEN
              r.payload_text::jsonb#>>'{{upstream,service}}'='ear'
              AND r.payload_text::jsonb#>>'{{upstream,import_scope}}'='{_IMPORT_SCOPE}'
            ELSE EXISTS(SELECT 1 FROM repair_scope a WHERE a.dtype='audio_ref'
              AND a.id=r.payload_text::jsonb->>'audio_ref_id'
              AND s.old_start>=a.old_start AND s.old_end<=a.old_end) END)
    ) <> expected THEN
        RAISE EXCEPTION 'recording identities, index, or parent boundaries differ';
    END IF;
    IF EXISTS(SELECT 1 FROM ear_m_adapter.raw_records r
        JOIN repair_scope a ON a.dtype='audio_ref' AND r.payload_text::jsonb->>'audio_ref_id'=a.id
        LEFT JOIN repair_scope s ON s.id=r.id WHERE s.id IS NULL) THEN
        RAISE EXCEPTION 'recording cohort has related rows outside the manifest';
    END IF;
    SELECT count(*) FILTER(WHERE (r.event_start,r.event_end)=(s.old_start,s.old_end)),
           count(*) FILTER(WHERE (r.event_start,r.event_end)=(s.new_start,s.new_end))
    INTO matched_old, matched_new
    FROM ear_m_adapter.raw_records r JOIN repair_scope s ON s.id=r.id AND r.seq=1;
{check}
END;
$repair$;
{"ROLLBACK" if mode == "check" else "COMMIT"};
"""


def _apply_body(previous: str, following: str) -> str:
    return f"""\n    IF matched_{following}=expected THEN
        RAISE NOTICE 'recording metadata already in the requested state';
        RETURN;
    END IF;
    IF EXISTS(SELECT 1 FROM storage.snapshot_items p JOIN repair_scope s ON p.item_key=s.id||'/1'
        JOIN storage.snapshot_leases l ON l.snapshot_id=p.snapshot_id
        WHERE p.kind='raw' AND l.expires_at>clock_timestamp()) THEN
        RAISE EXCEPTION 'wait for snapshots of affected recordings to close or expire';
    END IF;
    UPDATE ear_m_adapter.raw_records r SET
        event_start=s.{following}_start, event_end=s.{following}_end,
        record_text=jsonb_set(jsonb_set(r.record_text::jsonb, '{{event_start}}',
            to_jsonb(to_char(s.{following}_start,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))),
            '{{event_end}}', to_jsonb(to_char(s.{following}_end,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
        )::text
    FROM repair_scope s WHERE r.id=s.id AND r.seq=1
        AND (r.event_start,r.event_end)=(s.{previous}_start,s.{previous}_end);
    GET DIAGNOSTICS changed=ROW_COUNT;
    IF changed<>expected THEN RAISE EXCEPTION 'recording update count differs'; END IF;
    UPDATE storage.type_revisions SET revision=revision+1
        WHERE data_type IN (SELECT DISTINCT dtype FROM repair_scope);
    GET DIAGNOSTICS changed=ROW_COUNT;
    IF changed<>3 THEN RAISE EXCEPTION 'missing recording type revisions'; END IF;
    UPDATE storage.meta SET commit_seq=commit_seq+1 WHERE singleton;
    RAISE NOTICE 'affected recording timestamps repaired: %', expected;"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "apply", "revert"))
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--sha256", required=True, help="verified digest from independent receipt")
    args = parser.parse_args()
    try:
        with args.manifest.open("rb") as f:
            print(generate_sql(f.read(_LIMIT + 1), args.sha256, mode=args.mode), end="")
    except (OSError, ValueError, OverflowError):
        print("recording time repair: invalid or unreadable manifest", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
