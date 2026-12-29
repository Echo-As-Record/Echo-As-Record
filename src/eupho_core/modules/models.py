"""应用公开目录和调用信封。客户端不能指定用户、模块运行实例或绑定。"""

from typing import Annotated, Any, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..gateway.payload import validate_json

Object = dict[str, Any]
Permission = Literal[
    "records.read",
    "records.update",
    "records.delete",
    "processing.read",
    "processing.submit",
    "raw_data.read_metadata",
    "raw_data.read_content",
    "raw_data.create",
    "model.invoke",
    "data.egress",
    "background.run",
]
PERMISSION_COUNT = len(get_args(Permission))
Variant = Literal["default", "desktop", "phone"]
Segment = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
ModuleName = Annotated[
    str, Field(pattern=rf"^{Segment}\.{Segment}\.{Segment}$", max_length=194)
]
Method = Annotated[str, Field(pattern=rf"^{Segment}$", max_length=64)]
Version = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", max_length=21)
]
ScopeID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,96}$")]
AppRevision = Annotated[
    str,
    Field(
        strict=True,
        pattern=r"^[0-9a-f]{64}$",
        description="应用内容指纹；同一模块的软件版本和内容不变时保持稳定",
    ),
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Scope(StrictModel):
    id: ScopeID
    target: str = Field(
        min_length=1, max_length=255, description="外发目标，不是可调用地址"
    )
    purpose: str = Field(min_length=1, max_length=256, description="本次用途")
    categories: list[Method] = Field(
        min_length=1, max_length=32, description="允许的数据类别"
    )

    @model_validator(mode="after")
    def valid(self) -> Self:
        if (
            not self.purpose.strip()
            or not self.target.strip()
            or len(set(self.categories)) != len(self.categories)
        ):
            raise ValueError("invalid scope")
        return self


class Needs(StrictModel):
    permissions: list[Permission] = Field(
        default_factory=list[Permission], description="方法需要的完整权限集合"
    )
    scope_ids: list[ScopeID] = Field(
        default_factory=list, description="方法要求明确批准的外发范围"
    )


class Frontend(StrictModel):
    runtime: Version
    size: int = Field(gt=0, le=32 * 1024 * 1024, description="完整 ZIP 的字节数")
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class AppFailure(StrictModel):
    code: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")
    message: str = Field(min_length=1, max_length=1024)
    details: object | None = None


class AppGrant(StrictModel):
    id: ModuleName
    role: Literal["app"]
    enabled: bool
    granted_permissions: list[Permission]
    granted_scopes: list[Scope] = Field(
        description="本人批准的完整外发范围，包括离线时的目标与用途"
    )
    policy_revision: str = Field(
        pattern="^[0-9a-f]{64}$", description="只用于对应列表和操作的账号修订"
    )


class AppModule(AppGrant):
    has_settings: Literal[True] | None = Field(
        default=None, description="声明个人业务设置时为 true，否则省略"
    )
    name: str
    version: str
    description: str | None = None
    app_revision: AppRevision
    frontend: dict[Variant, Frontend]
    exports: dict[Method, Needs]
    requested_permissions: list[Permission]
    egress_scopes: list[Scope]
    icon: bool


class AccessChange(StrictModel):
    base_policy_revision: str = Field(
        pattern="^[0-9a-f]{64}$", description="上次读取的在线应用修订"
    )
    enabled: bool = Field(description="启用不自动授权。停用时仅可保留或缩减已有授权")
    granted_permissions: list[Permission] = Field(
        max_length=PERMISSION_COUNT, description="完整授予集合，不是增量"
    )
    granted_scope_ids: list[ScopeID] = Field(
        default_factory=list, max_length=32, description="完整外发范围；省略等于清空"
    )

    @model_validator(mode="after")
    def check(self) -> Self:
        if (
            len(set(self.granted_permissions)) != len(self.granted_permissions)
            or len(set(self.granted_scope_ids)) != len(self.granted_scope_ids)
            or bool(self.granted_scope_ids)
            != ("data.egress" in self.granted_permissions)
        ):
            raise ValueError("权限或外发范围不一致")
        return self


class AppCall(StrictModel):
    app_id: ModuleName
    app_revision: AppRevision
    method: Method
    arguments: Object = Field(description="不与可信上下文合并的应用业务参数")
    response_type: Literal["json", "binary"] = "json"

    @model_validator(mode="after")
    def safe(self) -> Self:
        if any(len(x) > 64 for x in self.app_id.split(".")):
            raise ValueError("invalid module")
        validate_json(self.arguments)
        return self


class Missing(BaseModel):
    app_id: ModuleName
    app_revision: AppRevision
    policy_revision: str
    method: Method
    missing_permissions: list[Permission]
    missing_scope_ids: list[ScopeID]
