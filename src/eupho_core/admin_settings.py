"""管理员维护的实例级设置。每次读取一整行，不缓存，不涉及模块个人设置。"""

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import ActiveDatabase, CurrentUser
from .database import Database
from .http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    FORBIDDEN,
    INVALID_JSON,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from .http.json_body import strict_body


class AdminSettings(BaseModel):
    """完整的实例设置。初始值仅用于建库，写入时三项均必填。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    registration_enabled: bool = Field(
        description="是否允许公开注册普通账号，默认关闭。", examples=[False]
    )
    session_days: int = Field(
        ge=1,
        le=3650,
        description="新会话有效天数，每天 24 小时，默认 90 天。不改变已有会话。",
        examples=[90],
    )
    max_upload_bytes: int = Field(
        ge=1,
        le=2**63 - 1,
        description="单个原始文件的上传上限（字节），默认 512 MiB。不影响已存文件。",
        examples=[536870912],
    )


def read_settings(db: Database) -> AdminSettings:
    with db.connect() as conn:
        row = conn.execute(
            """SELECT registration_enabled, session_days, max_upload_bytes
               FROM admin_settings WHERE singleton"""
        ).fetchone()
    return AdminSettings.model_validate(row)


def _require_admin(user: CurrentUser) -> None:
    if not user.is_admin:
        raise ApiError(FORBIDDEN)


router = APIRouter(tags=["实例管理"], dependencies=[Depends(_require_admin)])


@router.get(
    "/admin/settings",
    summary="读取实例设置",
    response_description="当前已保存的完整实例设置",
    responses=problem_responses(UNAUTHORIZED, FORBIDDEN),
)
def get_settings(db: ActiveDatabase) -> AdminSettings:
    """仅实例管理员凭有效令牌读取，可安全重试。不包含任何账号的模块个人设置。"""
    return read_settings(db)


async def _check_body(request: Request) -> None:
    # 缺少整个请求体时由模型校验返回 422，定位到根 #。
    if await request.body():
        await strict_body(request)


@router.put(
    "/admin/settings",
    summary="替换实例设置",
    response_description="本次原子写入的完整实例设置",
    dependencies=[Depends(_check_body)],
    responses=problem_responses(
        UNAUTHORIZED,
        FORBIDDEN,
        BAD_REQUEST,
        INVALID_JSON,
        CONTENT_TOO_LARGE,
        UNSUPPORTED_MEDIA_TYPE,
        VALIDATION_ERROR,
    ),
)
def replace_settings(db: ActiveDatabase, settings: AdminSettings) -> AdminSettings:
    """仅实例管理员。提交完整 UTF-8 JSON 对象（最多 16 KiB），不允许重复键。
    保存后无需重启，新注册、登录与上传请求使用新值，进行中的请求沿用原快照。
    重复写入相同值效果相同；并发时以最后提交的整组为准，超时先重读，避免覆盖他人修改。
    """
    with db.connect() as conn:
        row = conn.execute(
            """UPDATE admin_settings SET registration_enabled = %s, session_days = %s,
                      max_upload_bytes = %s WHERE singleton
               RETURNING registration_enabled, session_days, max_upload_bytes""",
            (
                settings.registration_enabled,
                settings.session_days,
                settings.max_upload_bytes,
            ),
        ).fetchone()
        return AdminSettings.model_validate(row)
