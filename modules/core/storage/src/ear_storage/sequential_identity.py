"""Account-local sequential identities. Use only within the existing bounded batch transaction."""

from __future__ import annotations

from collections.abc import Collection

import psycopg
from ear_storage_client.raw_envelope import SequentialKey

DDL_V15 = (
    "ALTER TABLE storage.identity ADD COLUMN collection_channel_id text, "
    "ADD COLUMN preprocessor_id text, ADD COLUMN preprocessor_version text, "
    "ADD CONSTRAINT sequential_provenance CHECK ((collection_channel_id IS NULL "
    "AND preprocessor_id IS NULL AND preprocessor_version IS NULL) OR "
    "(kind='raw_record' AND collection_channel_id IS NOT NULL AND preprocessor_id IS NOT NULL "
    "AND preprocessor_version IS NOT NULL AND adapter_version IS NULL AND dedup_key IS NOT NULL))",
    "CREATE UNIQUE INDEX sequential_dedup ON storage.identity "
    "(collection_channel_id,data_type,preprocessor_id,preprocessor_version,dedup_key) "
    "WHERE collection_channel_id IS NOT NULL",
)


def existing_sequential(
    conn: psycopg.Connection, keys: Collection[SequentialKey]
) -> dict[SequentialKey, str]:
    """One indexed projection over precisely the requested keys, not an account-wide scan."""
    if not keys:
        return {}
    ordered = sorted(keys)
    rows = conn.execute(
        "SELECT i.collection_channel_id,i.data_type,i.preprocessor_id,i.preprocessor_version,"
        "i.dedup_key,i.id FROM storage.identity i "
        "JOIN unnest(%s::text[],%s::text[],%s::text[],%s::text[],%s::text[]) k(c,t,p,v,d) "
        "ON (i.collection_channel_id,i.data_type,i.preprocessor_id,i.preprocessor_version,"
        "i.dedup_key)=(k.c,k.t,k.p,k.v,k.d) WHERE i.collection_channel_id IS NOT NULL",
        tuple([key[n] for key in ordered] for n in range(5)),
    )
    return {(c, t, p, v, d): record_id for c, t, p, v, d, record_id in rows}
