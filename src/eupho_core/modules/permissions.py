"""Core 维护的权限说明。应用只能引用权限 ID，不能替换风险提示。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import Permission


class PermissionDefinition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    id: Permission = Field(description="稳定权限标识，与字典键相同")
    name: str = Field(description="授权页标题，纯文本")
    description: str = Field(description="Core 定义的授权范围与后果，纯文本")
    category: str = Field(description="显示分组，不代表权限继承关系")
    risk: Literal["sensitive", "write", "destructive", "egress", "background"] = Field(
        description="展示风险提示的类别，不决定是否授权"
    )
    requires_scopes: bool = Field(default=False, description="必须同时确认具体外发范围")


_DEFINITIONS = (
    PermissionDefinition(
        id="records.read",
        name="读取记录",
        category="records",
        risk="sensitive",
        description="读取你的全部记录，包括未来新增类型、正文、结构化数据和对应格式定义。",
    ),
    PermissionDefinition(
        id="records.update",
        name="修改记录",
        category="records",
        risk="write",
        description="按你的操作修改记录内容或时间，修改会标记为你的陈述，原内容没有历史版本。",
    ),
    PermissionDefinition(
        id="records.delete",
        name="删除记录",
        category="records",
        risk="destructive",
        description="永久删除你选定的记录，无法撤销；来源原件仍会保留。",
    ),
    PermissionDefinition(
        id="raw_data.read_metadata",
        name="读取原件信息",
        category="raw_data",
        risk="sensitive",
        description="查看你所有原件的文件名、采集时间、设备标识、采集说明和文件摘要等信息。",
    ),
    PermissionDefinition(
        id="raw_data.read_content",
        name="读取原始文件",
        category="raw_data",
        risk="sensitive",
        description="读取你的录音、图片、位置文件等原件的全部或部分内容。",
    ),
    PermissionDefinition(
        id="raw_data.create",
        name="上传原始数据",
        category="raw_data",
        risk="write",
        description="在你的账号下保存新原件，占用存储空间，创建基础记录，并可能触发已授权的处理器。",
    ),
    PermissionDefinition(
        id="processing.read",
        name="读取处理任务",
        category="processing",
        risk="sensitive",
        description="查看你的处理历史、失败原因、部分成功缺口、在线处理器和有效输入授权范围。",
    ),
    PermissionDefinition(
        id="processing.submit",
        name="发起处理任务",
        category="processing",
        risk="write",
        description="请求已授权处理器执行处理、重处理或失败重试，可能批量消耗计算资源并产生新记录。",
    ),
    PermissionDefinition(
        id="model.invoke",
        name="调用模型",
        category="model",
        risk="write",
        description="请求使用模型，可能消耗计算资源或产生费用。当前 Core 尚未开放此回调。",
    ),
    PermissionDefinition(
        id="data.egress",
        name="向外部发送数据",
        category="data",
        risk="egress",
        requires_scopes=True,
        description="按你另行确认的目标、用途和数据类别向外部发送数据，已发送的数据可能无法追回。",
    ),
    PermissionDefinition(
        id="background.run",
        name="在后台运行",
        category="background",
        risk="background",
        description="在你未主动操作时执行后台工作。当前 Core 尚未开放受保护的后台回调。",
    ),
)


def permission_definitions() -> dict[Permission, PermissionDefinition]:
    return {definition.id: definition for definition in _DEFINITIONS}
