import hashlib
import math
import re
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Annotated
from uuid import UUID

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from common import Identifier, Timestamp
from config import AuthConfig
from database import Database
from errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    RATE_LIMIT_EXCEEDED,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
    problem_responses,
)

REGISTRATION_DISABLED = ErrorDefinition(
    "registration-disabled", "当前实例未开放注册", 403
)
USERNAME_TAKEN = ErrorDefinition("username-taken", "用户名已被占用", 409)
INVALID_CREDENTIALS = ErrorDefinition("invalid-credentials", "用户名或密码错误", 401)

_passwords = PasswordHasher(type=Type.ID)
_bearer = HTTPBearer(auto_error=False, description="登录时获取的不透明令牌")


class User(BaseModel):
    id: int = Field(gt=0, description="实例内永久用户编号", examples=[3])
    username: str = Field(description="小写登录名", examples=["alice"])
    display_name: str = Field(description="展示名，可重复", examples=["Alice"])
    is_admin: bool = Field(description="是否为实例管理员", examples=[False])


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    username: Annotated[str, AfterValidator(str.lower)] = Field(
        min_length=3,
        max_length=32,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$",
        description="登录名，按小写匹配，不去除空格",
        examples=["Alice"],
    )
    password: str = Field(
        min_length=8,
        max_length=128,
        repr=False,
        description="区分大小写，保留首尾空格，长度按 Unicode 码点计算",
        json_schema_extra={"format": "password", "writeOnly": True},
        examples=["synthetic-password"],
    )


class RegisterRequest(Credentials):
    display_name: str = Field(
        default_factory=str,  # 仅省略时留空；显式空串仍由 min_length 拒绝。
        min_length=1,
        max_length=64,
        description="展示名，去除首尾空白，不含控制字符或换行。省略时使用小写登录名。",
        examples=["Alice"],
    )

    @field_validator("display_name", mode="before")
    @classmethod
    def trim_display_name(cls, value: object) -> object:
        if isinstance(value, str):
            if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value):
                raise ValueError("展示名不能包含控制字符或换行")
            return value.strip()
        return value


class LoginRequest(Credentials):
    device_id: Identifier = Field(
        description="客户端安装实例的 UUIDv7，不作为凭据",
        examples=["01941f29-7c00-7a31-8d92-34a6d38c1e73"],
    )


class LoginResponse(BaseModel):
    access_token: str = Field(
        repr=False,
        description="不透明 Bearer 令牌，仅本次返回",
        examples=["example-opaque-access-token"],
    )
    expires_at: Timestamp = Field(
        description="令牌的固定过期时间（UTC）",
        examples=["2027-03-18T00:00:00.000000Z"],
    )
    user: User = Field(description="签发时的用户快照")


class _AttemptLimit:
    """每个进程按来源和接口计数，另限制同时执行的 Argon2 操作占用的内存。"""

    def __init__(self) -> None:
        self.lock = Lock()
        self.reset_at = monotonic() + 60
        self.counts: dict[tuple[str, str], int] = {}
        self.slots = BoundedSemaphore(2)

    @contextmanager
    def attempt(self, request: Request) -> Generator[None]:
        key = (request.client.host if request.client else "", request.url.path)
        with self.lock:
            now = monotonic()
            if now >= self.reset_at:
                self.counts.clear()
                self.reset_at = now + 60
            count = self.counts.get(key, 0)
            if count >= 10 or (not count and len(self.counts) >= 1024):
                retry = math.ceil(self.reset_at - now)
                raise HTTPException(429, headers={"Retry-After": str(retry)})
            self.counts[key] = count + 1
        if not self.slots.acquire(blocking=False):
            raise HTTPException(429, headers={"Retry-After": "1"})
        try:
            yield
        finally:
            self.slots.release()


def _create_user(db: Database, data: RegisterRequest, *, admin: bool) -> User | None:
    password_hash = _passwords.hash(data.password)
    with db.connect() as conn:
        if admin:
            # 将多个 CLI 进程的首次检查和创建串行化，不依赖用户编号。
            conn.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
            if conn.execute("SELECT 1 FROM users WHERE is_admin LIMIT 1").fetchone():
                raise ValueError("已初始化管理员")
        row = conn.execute(
            """INSERT INTO users (username, display_name, is_admin, password_hash)
               VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING
               RETURNING id, username, display_name, is_admin""",
            (data.username, data.display_name or data.username, admin, password_hash),
        ).fetchone()
        return User.model_validate(row) if row else None


def create_admin(db: Database, username: str, password: str) -> User:
    """仅供 CLI。输入无效、管理员已存在或用户名被占用抛 ValueError；数据库错误上抛。"""
    try:
        data = RegisterRequest(username=username, password=password)
    except ValidationError:
        raise ValueError("用户名或密码不符合要求") from None
    user = _create_user(db, data, admin=True)
    if user is None:
        raise ValueError(USERNAME_TAKEN.title)
    return user


def _authenticate(db: Database, data: Credentials) -> User:
    with db.connect() as conn:
        row = conn.execute(
            """SELECT id, username, display_name, is_admin, password_hash
               FROM users WHERE username = %s""",
            (data.username,),
        ).fetchone()
    if row is None:
        # 即使账号不存在，也执行一次相同成本的密码计算。
        _passwords.hash(data.password)
        raise ApiError(INVALID_CREDENTIALS)
    try:
        _passwords.verify(row.pop("password_hash"), data.password)
    except VerifyMismatchError:
        raise ApiError(INVALID_CREDENTIALS) from None
    return User.model_validate(row)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _issue_session(
    db: Database, user: User, device_id: UUID, days: int
) -> LoginResponse:
    token = secrets.token_urlsafe(32)
    with db.connect() as conn:
        row = conn.execute(
            """INSERT INTO sessions (user_id, device_id, token_hash, expires_at)
               VALUES (%s, %s, %s, statement_timestamp() + %s * interval '24 hours')
               ON CONFLICT (user_id, device_id) DO UPDATE
               SET token_hash = excluded.token_hash, expires_at = excluded.expires_at
               RETURNING expires_at""",
            (user.id, device_id, _digest(token), days),
        ).fetchone()
        assert row is not None
        return LoginResponse(
            access_token=token, expires_at=row["expires_at"], user=user
        )


def _token_hash(
    request: Request,
    auth: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> bytes:
    if auth is None or len(request.headers.getlist("authorization")) != 1:
        raise ApiError(UNAUTHORIZED)
    return _digest(auth.credentials)


STORAGE_NOT_CONFIGURED = ErrorDefinition(
    "storage-not-configured", "当前实例仅提供接口文档", 503
)


def _database(request: Request) -> Database:
    db = request.app.state.database
    if db is None:
        raise ApiError(STORAGE_NOT_CONFIGURED)
    return db


ActiveDatabase = Annotated[Database, Depends(_database)]


def current_user(
    db: ActiveDatabase, token_hash: Annotated[bytes, Depends(_token_hash)]
) -> User:
    """从当前有效会话读取用户及其最新权限，不延长会话。"""
    with db.connect() as conn:
        row = conn.execute(
            """SELECT id, username, display_name, is_admin FROM users
               JOIN sessions ON users.id = sessions.user_id
               WHERE token_hash = %s AND expires_at > statement_timestamp()""",
            (token_hash,),
        ).fetchone()
    if row is None:
        raise ApiError(UNAUTHORIZED)
    return User.model_validate(row)


CurrentUser = Annotated[User, Depends(current_user)]


def build_auth_router(config: AuthConfig) -> APIRouter:
    router = APIRouter(tags=["账号与会话"])
    limit = _AttemptLimit()
    body_errors = (
        INVALID_JSON,
        BAD_REQUEST,
        CONTENT_TOO_LARGE,
        VALIDATION_ERROR,
        RATE_LIMIT_EXCEEDED,
    )

    @router.post(
        "/auth/register",
        summary="注册普通账号",
        status_code=201,
        response_description="新建的用户，不签发令牌",
        responses=problem_responses(
            *body_errors, REGISTRATION_DISABLED, USERNAME_TAKEN
        ),
    )
    def register(request: Request, data: RegisterRequest, db: ActiveDatabase) -> User:
        """默认关闭。无需认证，不绑定设备。超时后不要自动重试，重名不代表上次注册成功。"""
        if not config.registration_enabled:
            raise ApiError(REGISTRATION_DISABLED)
        with limit.attempt(request):
            user = _create_user(db, data, admin=False)
        if user is None:
            raise ApiError(USERNAME_TAKEN)
        return user

    @router.post(
        "/auth/login",
        summary="密码登录",
        response_description="令牌、过期时间与用户信息",
        responses=problem_responses(*body_errors, INVALID_CREDENTIALS),
    )
    def login(
        request: Request, response: Response, data: LoginRequest, db: ActiveDatabase
    ) -> LoginResponse:
        """无需已有令牌。成功后替换同账号同设备的旧会话，失败时保留。超时可能已替换，不自动重试。"""
        with limit.attempt(request):
            user = _authenticate(db, data)
        response.headers["Cache-Control"] = "no-store"
        return _issue_session(db, user, data.device_id, config.session_days)

    @router.get(
        "/users/me",
        summary="查询当前用户",
        response_description="当前用户信息",
        responses=problem_responses(UNAUTHORIZED),
    )
    def me(response: Response, user: CurrentUser) -> User:
        """用 Bearer 令牌核对账号和权限，不续期，可安全重试。"""
        response.headers["Cache-Control"] = "no-store"
        return user

    @router.post(
        "/auth/logout",
        summary="退出当前会话",
        status_code=204,
        response_description="当前会话已撤销，无响应体",
        responses=problem_responses(UNAUTHORIZED),
    )
    def logout(
        db: ActiveDatabase, token_hash: Annotated[bytes, Depends(_token_hash)]
    ) -> Response:
        """只撤销当前 Bearer 令牌，不影响其他设备。重复退出返回 401，也可完成本地退出。"""
        with db.connect() as conn:
            deleted = conn.execute(
                "DELETE FROM sessions WHERE token_hash = %s AND expires_at > statement_timestamp()",
                (token_hash,),
            )
            if not deleted.rowcount:
                raise ApiError(UNAUTHORIZED)
        return Response(status_code=204)

    return router
