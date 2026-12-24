"""处理器开发入口：账号可显式启停和重处理，不能领取任务或提交结果。"""

from fastapi import APIRouter

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    problem_responses,
)
from .tasks import (
    CONFLICT,
    DISABLED,
    INPUT_DENIED,
    MISMATCH,
    STALE,
    Access,
    Latest,
    RunRequest,
    Task,
    access,
    latest_task,
    request_run,
    resolve,
    task_by_id,
)

router = APIRouter(tags=["处理任务"])
_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)
_WRITE = (*_READ, BAD_REQUEST, INVALID_JSON, CONTENT_TOO_LARGE, STALE)
_ACCESS = "/processors/{processor_id}/access"
_PROCESS = "/raw-data/{raw_data_id}/processing/{processor_id}"


@router.get(
    _ACCESS,
    deprecated=True,
    summary="读取当前账号处理器开关（兼容）",
    response_description="启用状态及当前修订",
    responses=problem_responses(*_READ),
)
def policy(processor_id: str, db: ActiveDatabase, user: CurrentUser) -> Access:
    """请改用 GET /modules 或 GET /modules/{installation_id}。仅兼容原有两个处理器，首次使用默认停用，修订为 null。"""
    return access(db, user.id, resolve(processor_id))


@router.put(
    _ACCESS,
    deprecated=True,
    summary="设置当前账号处理器开关（兼容）",
    response_description="写入后的状态及修订",
    responses=problem_responses(*_WRITE),
)
def configure(
    processor_id: str, change: Access, db: ActiveDatabase, user: CurrentUser
) -> Access:
    """请改用 PUT /modules/{installation_id}/access。兼容接口沿用旧版 UUID 修订，与模块接口共用同一开关。超时或修订冲突先重读。"""
    return access(db, user.id, resolve(processor_id), change)


@router.get(
    _PROCESS,
    summary="查询指定来源最近创建的处理批次",
    response_description="最新批次或空值",
    responses=problem_responses(*_READ),
)
def latest(
    raw_data_id: Identifier, processor_id: str, db: ActiveDatabase, user: CurrentUser
) -> Latest:
    """仅查询本人原始数据。没有任务、成功零条和失败分别表示；只读可重试。"""
    return latest_task(db, user.id, raw_data_id, processor_id)


@router.post(
    _PROCESS,
    summary="重新处理或重试失败批次",
    response_description="对应批次的当前状态，排队不代表成功",
    responses=problem_responses(*_WRITE, DISABLED, INPUT_DENIED, CONFLICT, MISMATCH),
)
def submit(
    raw_data_id: Identifier,
    processor_id: str,
    request: RunRequest,
    db: ActiveDatabase,
    user: CurrentUser,
) -> Task:
    """仅限已启用且输入范围已确认的匹配处理器。直接提交 /modules 中该处理器的 policy_revision；兼容旧版 UUID 修订。新批次与旧记录共存；失败重试沿用原批次。超时只按原请求标识和参数重发。"""
    return request_run(db, user.id, raw_data_id, processor_id, request)


@router.get(
    "/processing/{processing_id}",
    summary="按批次 ID 查询处理状态",
    response_description="当前用户的批次状态",
    responses=problem_responses(*_READ),
)
def detail(processing_id: Identifier, db: ActiveDatabase, user: CurrentUser) -> Task:
    """可重试。他人批次和不存在的批次均返回 404。成功时可按 processing_id 查询记录。"""
    return task_by_id(db, user.id, processing_id)
