import hashlib
import re
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from threading import BoundedSemaphore
from typing import Annotated
from uuid import UUID

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from .common import Identifier, Timestamp, UserID
from .config import AuthConfig
from .database import Database
from .http.errors import (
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
    id: UserID = Field(description="实例内永久用户编号", examples=[3])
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


def _insert_user(
    conn: Connection[DictRow],
    username: str,
    display_name: str,
    password_hash: str,
    *,
    admin: bool,
) -> User | None:
    row = conn.execute(
        """INSERT INTO users (username, display_name, is_admin, password_hash)
           VALUES (%s, %s, %s, %s) ON CONFLICT (username) DO NOTHING
           RETURNING id, username, display_name, is_admin""",
        (username, display_name or username, admin, password_hash),
    ).fetchone()
    return User.model_validate(row) if row else None


def _create_user(db: Database, data: RegisterRequest) -> User | None:
    password_hash = _passwords.hash(data.password)
    with db.connect() as conn:
        return _insert_user(
            conn, data.username, data.display_name, password_hash, admin=False
        )


def prepare_admin(username: str, password: str) -> tuple[str, str]:
    """沿用账号输入规则，在初始化事务外规范化登录名并生成密码哈希。"""
    try:
        data = Credentials(username=username, password=password)
    except ValidationError:
        raise ValueError("用户名或密码不符合要求") from None
    return data.username, _passwords.hash(data.password)


def initialize_admin(
    conn: Connection[DictRow], username: str, password_hash: str
) -> User:
    """在调用方的初始化事务中写入 prepare_admin 的结果。"""
    conn.execute("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE")
    if conn.execute("SELECT 1 FROM users WHERE is_admin LIMIT 1").fetchone():
        raise ValueError("已初始化管理员")
    user = _insert_user(conn, username, username, password_hash, admin=True)
    if user is None:
        raise ValueError(USERNAME_TAKEN.title)
    return user


def create_admin(db: Database, username: str, password: str) -> User:
    """供测试在独立数据库中创建首位管理员。"""
    prepared = prepare_admin(username, password)
    with db.connect() as conn:
        return initialize_admin(conn, *prepared)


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
SessionDigest = Annotated[bytes, Depends(_token_hash)]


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


def build_auth_router(config: AuthConfig | None = None) -> APIRouter:
    """正式请求使用入口读取的实例快照；显式传入 config 仅用于隔离测试。"""
    router = APIRouter(tags=["账号与会话"])
    # 注册与登录共用两个名额，限制 Argon2 的并发内存开销。
    slots = BoundedSemaphore(2)

    @contextmanager
    def password_slot() -> Generator[None]:
        if not slots.acquire(blocking=False):
            raise HTTPException(429, headers={"Retry-After": "1"})
        try:
            yield
        finally:
            slots.release()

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
        """默认关闭，管理员可随时调整。无需认证，不绑定设备。超时后不要自动重试，重名不代表上次注册成功。

        注册与登录共享两个密码处理名额。并发已满时返回 429，遵守 Retry-After。
        """
        settings = config if config is not None else request.state.admin_settings
        if not settings.registration_enabled:
            raise ApiError(REGISTRATION_DISABLED)
        with password_slot():
            user = _create_user(db, data)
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
        """无需已有令牌。成功后替换同账号同设备的旧会话，失败时保留。超时可能已替换，不自动重试。

        会话有效期取请求开始时的实例设置，之后固定。注册与登录共享两个密码处理名额。并发已满时返回 429，遵守 Retry-After。
        """
        settings = config if config is not None else request.state.admin_settings
        with password_slot():
            user = _authenticate(db, data)
        response.headers["Cache-Control"] = "no-store"
        return _issue_session(db, user, data.device_id, settings.session_days)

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
