"""记录只按当前账号读写。写入时锁定一行并检查客户端看到的修订。"""

import json
from collections.abc import Callable
from datetime import timedelta
from typing import LiteralString
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json
from pydantic import MISSING, TypeAdapter

from ..database import Database
from ..event_query import INVALID_TIME_RANGE, event_conditions, event_page
from ..http.errors import NOT_FOUND, ApiError, ErrorDefinition
from ..raw_data.models import FormatName
from ..stats import Stats, count_groups
from .formats import render_content, validate_format
from .models import (
    Data,
    Record,
    RecordEdit,
    RecordFilter,
    RecordHistogram,
    RecordHistogramQuery,
    RecordPage,
    RecordQuery,
    RecordStatsQuery,
)

STALE_RECORD = ErrorDefinition("record-conflict", "记录已被修改，请重新读取", 409)
INVALID_DATA = ErrorDefinition("invalid-record-data", "内容与记录格式不匹配", 422)


def register_format(
    conn: Connection[DictRow], name: str, schema: Data, template: str
) -> None:
    """仅限受信安装事务。相同定义可重试；不能覆盖已用于解释历史数据的定义。"""
    TypeAdapter(FormatName).validate_python(name)
    validate_format(schema, template)
    conn.execute(
        """INSERT INTO record_formats (format, definition, template) VALUES (%s, %s, %s)
           ON CONFLICT (format) DO NOTHING""",
        (name, Json(schema), template),
    )
    definition, saved_template = read_format(conn, name)
    # Python 中 True == 1；按 JSON 比较，键顺序不影响定义。
    if saved_template != template or json.dumps(
        definition, sort_keys=True
    ) != json.dumps(schema, sort_keys=True):
        raise ValueError("记录格式已存在，请使用新的格式名")


def read_format(conn: Connection[DictRow], name: str) -> tuple[Data, str]:
    row = conn.execute(
        "SELECT definition, template FROM record_formats WHERE format = %s", (name,)
    ).fetchone()
    if row is None:
        raise LookupError("记录格式缺失")
    return row["definition"], row["template"]


def _conditions(query: RecordFilter) -> list[LiteralString]:
    where: list[LiteralString] = []
    if query.exclude_type:
        where.append("type <> ALL(%(exclude_type)s)")
    if query.raw_data_id is not None:
        where.append("raw_data_id = %(raw_data_id)s")
    if query.processing_id is not None:
        where.append("processing_id = %(processing_id)s")
    if query.producer is not None:
        where.append("producer = %(producer)s")
    if query.producer_version is not None:
        where.append("producer_version = %(producer_version)s")
    if query.evidence is not None:
        where.append("evidence = %(evidence)s")
    if query.format:
        where.append("format = ANY(%(format)s)")
    if query.created_after is not None:
        where.append("created_at > %(created_after)s")
    if query.updated_after is not None:
        where.append("updated_at > %(updated_after)s")
    return where


def record_stats(db: Database, user_id: int, query: RecordStatsQuery) -> Stats:
    where = event_conditions(query, _conditions(query))
    with db.connect() as conn:
        return count_groups(
            conn,
            "records",
            where,
            query.model_dump() | {"user_id": user_id},
            query.group_by,
        )


def record_histogram(
    db: Database, user_id: int, query: RecordHistogramQuery
) -> RecordHistogram:
    where = event_conditions(query, _conditions(query))
    assert query.start is not None and query.end is not None
    step = timedelta(seconds=query.interval_seconds)
    full, tail = divmod(query.end - query.start, step)
    counts = [0] * (full + bool(tail))
    with db.connect() as conn:
        # 桶数只约束输出，长区间的扫描也要有时限。
        conn.execute("SET LOCAL statement_timeout = '5s'")
        rows = conn.execute(
            "SELECT date_bin(%(step)s, started_at, %(start)s) AS bucket, count(*) AS count "
            f"FROM records WHERE {' AND '.join(where)} GROUP BY 1",
            query.model_dump() | {"user_id": user_id, "step": step},
        )
        for row in rows:
            counts[(row["bucket"] - query.start) // step] = row["count"]
    return RecordHistogram(
        start=query.start,
        end=query.end,
        interval_seconds=query.interval_seconds,
        total=sum(counts),
        counts=counts,
    )


def list_records(
    db: Database,
    user_id: int,
    query: RecordQuery,
    *,
    fits: Callable[[Record, str | None], bool] | None = None,
) -> RecordPage:
    items, cursor = event_page(
        db,
        user_id,
        query,
        collection="records",
        column=query.sort_by,
        conditions=_conditions(query),
        parse=Record.model_validate,
        fits=fits,
    )
    return RecordPage(items=items, next_cursor=cursor)


def get_record(db: Database, user_id: int, record_id: UUID) -> Record:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM records WHERE user_id = %s AND id = %s", (user_id, record_id)
        ).fetchone()
        if row is None:
            raise ApiError(NOT_FOUND)
        return Record.model_validate(row)


def _lock_current(
    conn: Connection[DictRow], user_id: int, record_id: UUID, base_revision: UUID
) -> Record:
    row = conn.execute(
        "SELECT * FROM records WHERE user_id = %s AND id = %s FOR UPDATE",
        (user_id, record_id),
    ).fetchone()
    if row is None:
        raise ApiError(NOT_FOUND)
    current = Record.model_validate(row)
    if current.revision != base_revision:
        raise ApiError(STALE_RECORD)
    return current


def update_record(
    db: Database, user_id: int, record_id: UUID, base_revision: UUID, edit: RecordEdit
) -> Record:
    with db.connect() as conn:
        current = _lock_current(conn, user_id, record_id, base_revision)
        start = current.started_at if edit.started_at is MISSING else edit.started_at
        end = current.ended_at if edit.ended_at is MISSING else edit.ended_at
        zone = current.timezone if edit.timezone is MISSING else edit.timezone
        if end is not None and end <= start:
            raise ApiError(INVALID_TIME_RANGE)
        content, data = current.content, current.data
        if edit.content is not MISSING:
            if current.format is not None:
                raise ApiError(INVALID_DATA)
            content = edit.content
        if edit.data is not MISSING:
            if current.format is None:
                raise ApiError(INVALID_DATA)
            definition, template = read_format(conn, current.format)
            data = edit.data
            try:
                content = render_content(definition, template, data)
            except ValueError:
                raise ApiError(INVALID_DATA) from None
        # 即便只改时间或主动确认了相同文字，这也是一次明确的用户陈述。
        row = conn.execute(
            """UPDATE records SET started_at = %s, ended_at = %s, timezone = %s,
                   content = %s, data = %s, evidence = 'user_stated', revision = %s,
                   updated_at = greatest(clock_timestamp(), updated_at + interval '1 microsecond')
               WHERE user_id = %s AND id = %s RETURNING *""",
            (
                start,
                end,
                zone,
                content,
                Json(data) if data is not None else None,
                uuid7(),
                user_id,
                record_id,
            ),
        ).fetchone()
        return Record.model_validate(row)


def delete_record(
    db: Database, user_id: int, record_id: UUID, base_revision: UUID
) -> None:
    with db.connect() as conn:
        _lock_current(conn, user_id, record_id, base_revision)
        conn.execute(
            "DELETE FROM records WHERE user_id = %s AND id = %s", (user_id, record_id)
        )
