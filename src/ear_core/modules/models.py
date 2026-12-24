"""应用公开目录和调用信封。客户端不能指定用户、模块运行实例或绑定。"""

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..common import Identifier
from ..gateway.ui import validate_call
from ..processing.declarations import InputRule, ProcessorSpec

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
    id: ModuleName
    name: str = Field(min_length=1, max_length=128)
    role: Literal["app", "processor", "collector"]
    processor: ProcessorSpec | None = Field(
        default=None, description="处理器的输入输出声明及服务版本；不是使用许可"
    )
    version: str = Field(min_length=1, max_length=128)
    ui: dict[str, Variant] | None = None
    exports: list[Export] | None = None
    requested_permissions: list[Permission] = Field(default_factory=list[Permission])
    egress_scopes: list[Scope] = Field(default_factory=list[Scope])


class Module(Definition):
    granted_inputs: list[InputRule] | None = Field(
        default=None, description="处理器已确认的输入范围；停用期间不生效"
    )
    input_confirmation_required: bool | None = Field(
        default=None, description="处理器的输入声明超出此前确认范围，需用户确认新增部分"
    )
    installation_id: Identifier = Field(description="安装身份；重装换新")
    app_revision: Identifier = Field(description="本次交付修订，不是业务文档修订")
    enabled: bool = Field(description="当前账号是否已启用")
    availability: Literal["available", "partial", "unavailable"] = Field(
        description="当前导出服务的绑定情况，不代表用户已授权"
    )
    icon: bool
    policy_revision: str = Field(
        description="当前账号和交付下的策略修订，仅按相等比较；处理器手动重处理或重试时原样提交"
    )
    granted_permissions: list[Permission]
    granted_scope_ids: list[ScopeID]


class Directory(BaseModel):
    modules: list[Module] = Field(description="含未启用项，按模块 ID 升序")


class AccessChange(StrictModel):
    confirm_processor_inputs: bool = Field(
        default=False,
        description="仅用于启用中的处理器；明确确认本次读取的完整输入声明，不自动处理历史原件",
    )
    base_policy_revision: str = Field(
        min_length=1, max_length=128, description="上次读取的策略修订"
    )
    enabled: bool = Field(
        description="启用处理器仅自动处理此后首次上传的匹配原件；停用取消排队和在途任务，不删除记录。应用可只启用，不自动授权"
    )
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
    installation_id: Identifier
    app_revision: Identifier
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
    installation_id: Identifier
    app_revision: Identifier
    policy_revision: str
    service: Service
    method: Method
    missing_permissions: list[Permission]
    missing_scope_ids: list[ScopeID]
