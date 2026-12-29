"""本人现有记录中实际使用的类型、格式及其受限 Schema。"""

from typing import Literal, LiteralString

from pydantic import BaseModel, ConfigDict, Field

from ..database import Database
from ..event_query import decode_position, encode_position
from ..http.errors import NOT_FOUND, ApiError
from ..raw_data.models import FormatName
from .models import Data


class CatalogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的名称数")
    cursor: str | None = Field(default=None, description="同一目录下一页游标")


class CatalogPage(BaseModel):
    items: list[str] = Field(description="本人记录中的非空名称，去重后按名称升序")
    next_cursor: str | None = Field(description="下一页游标，末页为 null")


class FormatDefinition(BaseModel):
    format: FormatName
    definition: Data = Field(
        serialization_alias="schema", description="Core 支持的 JSON Schema 子集"
    )
    template: str = Field(description="从结构化数据生成纯文本正文的模板")


def catalog(
    db: Database, user_id: int, column: Literal["type", "format"], query: CatalogQuery
) -> CatalogPage:
    scope = f"record-catalog:{db.instance_id}:{user_id}:{column}".encode()
    after = (
        ""
        if query.cursor is None
        else decode_position(db.cursor_key, scope, query.cursor).decode("ascii")
    )
    # 明确列名白名单；空格式（纯文本）不出现在格式目录。
    field: LiteralString = (
        'type COLLATE "C"' if column == "type" else 'format COLLATE "C"'
    )
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {field} AS name FROM records WHERE user_id=%s AND {field} > %s ORDER BY name LIMIT %s",
            (user_id, after, query.limit + 1),
        ).fetchall()
    names: list[str] = [r["name"] for r in rows[: query.limit]]
    cursor = None
    if len(rows) > query.limit:
        cursor = encode_position(db.cursor_key, scope, names[-1].encode("ascii"))
    return CatalogPage(items=names, next_cursor=cursor)


def record_format(db: Database, user_id: int, name: str) -> FormatDefinition:
    # 用一个语句限定账号与格式可见性；不能由已知名字枚举其他账号或退役模块的定义。
    with db.connect() as conn:
        row = conn.execute(
            """SELECT format, definition, template FROM record_formats f WHERE f.format = %s
               AND EXISTS(SELECT 1 FROM records WHERE user_id=%s AND format=f.format)""",
            (name, user_id),
        ).fetchone()
    if row is None:
        raise ApiError(NOT_FOUND)
    return FormatDefinition.model_validate(row)
