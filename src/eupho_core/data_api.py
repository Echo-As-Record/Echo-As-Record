"""dev0-3 的统计与记录目录；静态路径先于记录和原件的 ID 路由注册。"""

from typing import Annotated

from fastapi import APIRouter, Query

from .auth import ActiveDatabase, CurrentUser
from .event_query import INVALID_CURSOR, INVALID_TIME_RANGE
from .http.errors import NOT_FOUND, UNAUTHORIZED, VALIDATION_ERROR, problem_responses
from .raw_data.models import FormatName
from .raw_data.query import RawStatsQuery, raw_stats
from .records.catalog import (
    CatalogPage,
    CatalogQuery,
    FormatDefinition,
    catalog,
    record_format,
)
from .records.models import RecordStatsQuery
from .records.storage import record_stats
from .stats import Stats

router = APIRouter()
_READ = (UNAUTHORIZED, VALIDATION_ERROR)


@router.get(
    "/records/types",
    tags=["记录"],
    summary="列出本人记录中实际使用的类型",
    responses=problem_responses(*_READ, INVALID_CURSOR),
)
def types(
    query: Annotated[CatalogQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> CatalogPage:
    """只列当前账号仍有记录的类型；按名称升序分页，包含基础记录类型。"""
    return catalog(db, user.id, "type", query)


@router.get(
    "/records/formats",
    tags=["记录"],
    summary="列出本人记录中实际使用的格式",
    responses=problem_responses(*_READ, INVALID_CURSOR),
)
def formats(
    query: Annotated[CatalogQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> CatalogPage:
    """只列当前账号仍有记录的非空格式名，不枚举全局注册表。"""
    return catalog(db, user.id, "format", query)


@router.get(
    "/record-formats/{format}",
    tags=["记录"],
    summary="读取本人记录格式的定义和模板",
    responses=problem_responses(*_READ, NOT_FOUND),
)
def definition(
    format: FormatName, db: ActiveDatabase, user: CurrentUser
) -> FormatDefinition:
    """仅可查询本人当前记录使用的格式；无匹配记录或格式不存在时返回 404。"""
    return record_format(db, user.id, format)


@router.get(
    "/records/stats",
    tags=["记录"],
    summary="统计本人记录",
    responses=problem_responses(*_READ, INVALID_TIME_RANGE),
)
def records(
    query: Annotated[RecordStatsQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> Stats:
    """沿用记录列表过滤，统计全部匹配结果，不接受游标或列表排序。"""
    return record_stats(db, user.id, query)


@router.get(
    "/raw-data/stats",
    tags=["原始数据"],
    summary="统计本人原件",
    responses=problem_responses(*_READ, INVALID_TIME_RANGE),
)
def originals(
    query: Annotated[RawStatsQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> Stats:
    """沿用原件列表过滤，按原件计数，不按处理结果或文件副本计数。"""
    return raw_stats(db, user.id, query)
