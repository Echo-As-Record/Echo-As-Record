"""Regression tests for attribution snapshot read and capture optimizations."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from unittest.mock import MagicMock

import pytest
from ear_contracts import new_id
from ear_storage import SnapshotLimits, SnapshotUnavailable, snapshots
from ear_storage.auth import Principal
from ear_storage_client import Query
from psycopg import sql


@pytest.fixture
def principal():
    return Principal("test", "recording_attribution", frozenset({"annotation"}), frozenset())


def test_item_filter_selects_supported_operations():
    first, second = new_id(), new_id()
    for method, args, fragment, params in (
        ("is_processed", ("worker", "event"), "kind='processed'", ["worker/event"]),
        ("get", (first,), "split_part", [[first]]),
        ("get_many", ([first, second],), "split_part", [[first, second]]),
        ("get_many", ((first,),), "split_part", [[first]]),
        ("get_system_record", (second,), "split_part", [[second]]),
        ("query", (Query("annotation"),), "data_type=%s", ["annotation"]),
    ):
        result = snapshots.attribution_item_filter(method, args)
        assert result is not None
        clause, values = result
        assert fragment in clause.as_string()
        assert values == params


def test_item_filter_falls_back_without_consuming_unbounded_inputs():
    class Oversized(list[str]):
        def __iter__(self) -> Iterator[str]:
            raise AssertionError("oversized batch was iterated")

    record_id = new_id()
    iterator = iter([record_id])
    for method, args in (
        ("get_many", (Oversized([record_id] * 1001),)),
        ("get_many", (iterator,)),
        ("get_many", ([],)),
        ("get_many", ([record_id, object()],)),
        ("get", ("not-an-id",)),
        ("is_processed", ("", "event")),
        ("is_processed", ("worker", "")),
        ("is_processed", ("worker\x00", "event")),
        ("is_processed", ("worker", "event\x00")),
        ("query", (Query("annotation", unreferenced_by=("activity", "parent")),)),
    ):
        assert snapshots.attribution_item_filter(method, args) is None
    assert next(iterator) == record_id


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize(
    ("key", "dtype", "value", "valid"),
    [
        ("v1", "", "1", True),
        ("v2", "", "1", False),
        ("v1", "annotation", "1", False),
        ("v1", "ungranted_type", "1", False),
        ("v1", "", "2", False),
        ("v1", "", "true", False),
        ("v1", "", "1.0", False),
        ("v1", "", "{", False),
    ],
)
def test_completion_index_validation_matches_full_reader(
    monkeypatch,
    principal,
    key,
    value,
    valid,
    scoped,
    dtype: str,
):
    monkeypatch.setattr(snapshots, "validate_lease", lambda *_: None)
    monkeypatch.setattr(snapshots, "one", lambda *_: (2, 100))
    profile = ('"recording_attribution"',)
    conn = MagicMock()

    def execute(statement, params):
        if isinstance(statement, str):
            return MagicMock(fetchone=lambda: profile)
        rendered = statement.as_string()
        rows = [("profile", "v1", "", profile[0])]
        if len(params) == 1 or "'completion_index'" in rendered:
            rows.insert(0, ("completion_index", key, dtype, value))
        assert (len(params) > 1) == scoped
        return rows

    conn.execute.side_effect = execute
    operation = ("get", (new_id(),)) if scoped else None
    if valid:
        reader = snapshots.load_reader(
            conn, principal, "lease", SnapshotLimits(), operation=operation
        )
        assert reader.completion_index
    else:
        with pytest.raises(SnapshotUnavailable, match=r"^invalid completion index metadata$"):
            snapshots.load_reader(conn, principal, "lease", SnapshotLimits(), operation=operation)


def test_grouped_visibility_matches_legacy_with_nullable_verdicts(monkeypatch, principal):
    monkeypatch.setattr(snapshots, "strict_scheduler", lambda *_: False)
    monkeypatch.setattr(snapshots, "has_type_revisions", lambda *_: False)
    monkeypatch.setattr(snapshots, "table", lambda _module, name: sql.Identifier(name))

    def trace_sql(_reads: list[str], *, text: str = "r.record_text", **_kwargs: object) -> sql.SQL:
        if text == "c.record_text":
            return sql.SQL("c.record_text")
        if text == "s.record_text":
            return sql.SQL("s.record_text")
        assert text == "r.record_text"
        return sql.SQL("r.record_text")

    monkeypatch.setattr(snapshots, "visible_trace_sql", trace_sql)
    conn = MagicMock()

    def execute(statement: object, _params: object = None) -> object:
        if isinstance(statement, str) and "to_regclass" in statement:
            return MagicMock(fetchone=lambda: (None,))
        return [("recording_attribution",)]

    conn.execute.side_effect = execute
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE system_records (id TEXT, seq INTEGER, data_type TEXT, record_text)"
        )
        db.executemany(
            "INSERT INTO system_records VALUES (?, ?, ?, ?)",
            [
                ("kept", 1, "annotation", True),
                ("kept", 2, "annotation", None),
                ("vetoed", 1, "annotation", True),
                ("vetoed", 2, "outside_projection", False),
                ("unknown", 1, "annotation", None),
                (None, 1, "annotation", False),
            ],
        )
        for enabled in ("0", "1"):
            monkeypatch.setenv("EAR_ATTR_GROUP_VISIBILITY", enabled)
            ((statement, params),) = (
                (statement, params)
                for statement, params in snapshots._sources(
                    conn, principal, profile="recording_attribution"
                )
                if params and params[0] == "system"
            )
            rendered = statement.as_string()
            assert ("AS MATERIALIZED" in rendered) == (enabled == "1")
            # Translate the PostgreSQL cast and single-type array binding only.
            translated = rendered.replace("%s::text", "?").replace("=ANY(%s)", " IN (?)")
            kind, (dtype,) = params
            assert db.execute(translated, (kind, dtype)).fetchall() == [
                ("system", "kept/1", "annotation", 1),
            ]
