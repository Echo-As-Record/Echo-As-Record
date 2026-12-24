"""登录用户的记录管理入口；处理器写入和应用授权不是这个接口的职责。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier
from ..event_query import INVALID_CURSOR, INVALID_TIME_RANGE
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from .models import Record, RecordEdit, RecordPage, RecordQuery
from .storage import (
    INVALID_DATA,
    STALE_RECORD,
    delete_record,
    get_record,
    list_records,
    update_record,
)

router = APIRouter(prefix="/records", tags=["记录"])
_COMMON = (UNAUTHORIZED, VALIDATION_ERROR)


class WriteCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_revision: Identifier = Field(
        description="用户看到的记录修订，原样传回，只能提供一次"
    )


def _condition(
    request: Request, query: Annotated[WriteCondition, Query()]
) -> Identifier:
    if len(request.query_params.getlist("base_revision")) != 1:
        raise ApiError(BAD_REQUEST)
    if request.method == "PATCH":
        media = (
            request.headers.get("content-type", "").partition(";")[0].strip().lower()
        )
        if media != "application/json":
            raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    return query.base_revision


Revision = Annotated[Identifier, Depends(_condition)]


@router.get(
    "",
    summary="查询记录列表",
    response_description="完整记录与下一页游标",
    responses=problem_responses(*_COMMON, INVALID_CURSOR, INVALID_TIME_RANGE),
)
def browse(
    query: Annotated[RecordQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> RecordPage:
    """仅当前账号。默认按事件时间重叠查询、起点倒序，同时间按 ID 同向排序。可重试。
    翻页不提供快照；按更新时间过滤无法发现删除，客户端应完整刷新所需事件时间范围。
    """
    return list_records(db, user.id, query)


@router.get(
    "/{record_id}",
    summary="获取记录详情",
    response_description="记录当前值及写入所需的修订",
    responses=problem_responses(*_COMMON, NOT_FOUND),
)
def detail(record_id: Identifier, db: ActiveDatabase, user: CurrentUser) -> Record:
    """可重试。不属于当前账号和已删除的记录均返回 404。来源 ID 不代表原件访问权限。"""
    return get_record(db, user.id, record_id)


@router.patch(
    "/{record_id}",
    summary="用户主动修改一条记录",
    response_description="修改后的完整记录，包含新修订",
    responses=problem_responses(
        *_COMMON,
        NOT_FOUND,
        BAD_REQUEST,
        INVALID_JSON,
        CONTENT_TOO_LARGE,
        UNSUPPORTED_MEDIA_TYPE,
        STALE_RECORD,
        INVALID_TIME_RANGE,
        INVALID_DATA,
    ),
)
def edit(
    record_id: Identifier,
    base_revision: Revision,
    changes: RecordEdit,
    db: ActiveDatabase,
    user: CurrentUser,
) -> Record:
    """只修改自己的记录。必须携带当前修订，正文或结构化数据与时间可一起修改；请求体最多 512 KiB。
    纯文本改 content；结构化记录只改 data，由服务端生成正文。写入后 evidence 为 user_stated。
    409 或结果未知时保留草稿并重读，不自动覆盖。没有历史版本，不改原始数据，不触发重算。
    """
    return update_record(db, user.id, record_id, base_revision, changes)


@router.delete(
    "/{record_id}",
    summary="用户删除一条记录",
    status_code=204,
    response_description="已删除，无响应体",
    responses=problem_responses(*_COMMON, NOT_FOUND, BAD_REQUEST, STALE_RECORD),
)
def remove(
    record_id: Identifier,
    base_revision: Revision,
    db: ActiveDatabase,
    user: CurrentUser,
) -> Response:
    """只删除本账号指定修订的记录，不可撤销，不影响来源及其他记录。重复删除返回 404。
    409 请重新加载并确认；超时可用同一修订重试，不能自动换用新修订。
    """
    delete_record(db, user.id, record_id, base_revision)
    return Response(status_code=204)
