"""应用公开目录和调用信封。客户端不能指定用户、模块运行实例或绑定。"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..gateway.ui import validate_call
from ..processing.declarations import V4ProcessorSpec

Object = dict[str, Any]
Permission = Literal[
    "records.read",
    "raw_data.read_metadata",
    "raw_data.read_content",
    "model.invoke",
    "data.egress",
    "background.run",
]
Slot = Literal["index", "load", "save", "delete", "generate"]
Segment = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
ModuleName = Annotated[
    str, Field(pattern=rf"^{Segment}\.{Segment}\.{Segment}$", max_length=194)
]
Service = Annotated[str, Field(pattern=rf"^{Segment}\.{Segment}$", max_length=129)]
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


class Export(StrictModel):
    service: Service
    version: Version
    methods: list[Method] = Field(min_length=1, max_length=32)
    slots: dict[Method, Slot]
    needs: dict[Method, Needs] = Field(
        default_factory=dict, description="按方法声明的额外能力；未声明即不需要"
    )


class Variant(StrictModel):
    schema_version: Literal[1]
    requires: list[str]


class Definition(StrictModel):
    """只读的 v4 安装快照；不再作为在线业务模型。"""

    id: ModuleName
    name: str = Field(min_length=1, max_length=128)
    role: Literal["app", "processor", "collector"]
    processor: V4ProcessorSpec | None = Field(
        default=None, description="处理器的输入输出声明及服务版本；不是使用许可"
    )
    version: str = Field(min_length=1, max_length=128)
    ui: dict[str, Variant] | None = None
    exports: list[Export] | None = None
    requested_permissions: list[Permission] = Field(default_factory=list[Permission])
    egress_scopes: list[Scope] = Field(default_factory=list[Scope])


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
    ui: dict[str, Variant]
    exports: list[Export]
    requested_permissions: list[Permission]
    egress_scopes: list[Scope]
    icon: bool


class AccessChange(StrictModel):
    base_policy_revision: str = Field(
        pattern="^[0-9a-f]{64}$", description="上次读取的在线应用修订"
    )
    enabled: bool = Field(description="启用不自动授权。停用时仅可保留或缩减已有授权")
    granted_permissions: list[Permission] = Field(
        max_length=6, description="完整授予集合，不是增量"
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


class AppCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_id: ModuleName
    app_revision: AppRevision
    service: Service
    version: Version
    method: Method
    arguments: Object = Field(
        description="业务参数；写操作须含客户端 UUIDv7 request_id"
    )

    @model_validator(mode="before")
    @classmethod
    def safe(cls, value: Object) -> Object:
        validate_call(value)
        return value


class Missing(BaseModel):
    app_id: ModuleName
    app_revision: AppRevision
    policy_revision: str
    service: Service
    method: Method
    missing_permissions: list[Permission]
    missing_scope_ids: list[ScopeID]
