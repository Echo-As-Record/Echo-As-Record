"""离线登记的处理器及 v4 旧授权兼容快照。这里只读安装快照，不加载第三方代码。"""

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from ..raw_data.models import RawData
from .declarations import InputRule, OutputRule, ProcessorSpec

if TYPE_CHECKING:
    from ..database import Database


TASK_SERVICE = "ear.task_context"


def task_delivery(installation: UUID, revision: UUID, proof: str) -> bytes:
    """只匹配本次交付，不接受 App、旧安装或旧转写处理器的证明。"""
    return hashlib.sha256(
        b"ear.task.v1\0" + installation.bytes + revision.bytes + proof.encode("ascii")
    ).digest()


@dataclass(frozen=True)
class Processor:
    id: str
    version: str
    spec: ProcessorSpec

    @property
    def legacy(self) -> bool:
        return self.id in LEGACY and self.spec.task_protocol is None

    @property
    def service(self) -> str:
        return self.spec.service

    def matches(self, raw: RawData) -> bool:
        return self.spec.matches(raw)


# 这两份不可变的 v4 快照只用于解读旧安装和检查显式切换上限。
# 不从新软件包推导历史授权；不包含算法、格式定义或可执行入口。
CONVERSATION = Processor(
    "demo.conversation.main",
    "0.1.0",
    ProcessorSpec(
        service="demo.processor",
        version="1.0",
        inputs=[InputRule(type="agent_conversation", formats=["demo.conversation.v1"])],
        outputs=[OutputRule(type="conversation_message", evidence="observed")],
    ),
)
SPEECH = Processor(
    "demo.speech.main",
    "0.1.0",
    ProcessorSpec(
        service="demo.speech",
        version="1.0",
        inputs=[
            InputRule(
                type="audio", unformatted=True, media_types=["audio/mp4", "audio/wav"]
            )
        ],
        outputs=[
            OutputRule(type="speech", format="demo.speech.v1", evidence="inferred")
        ],
    ),
)
LEGACY = {p.id: p for p in (CONVERSATION, SPEECH)}
RETIRED = ("demo.audio.main", "demo.segments.main")


def from_definition(definition: dict[str, Any]) -> Processor | None:
    if definition.get("role") != "processor":
        return None
    name = definition["id"]
    if name in RETIRED:
        return None
    if name in LEGACY and not definition.get("processor"):
        fixed = LEGACY[name]
        return fixed if fixed.version == definition["version"] else None
    if not definition.get("processor"):
        return None
    return Processor(
        name,
        definition["version"],
        ProcessorSpec.model_validate(definition["processor"]),
    )


@dataclass(frozen=True)
class Registration:
    processor: Processor
    installation_id: UUID
    revision: UUID

    @property
    def delivery(self) -> tuple[UUID, UUID]:
        return self.installation_id, self.revision


def registered(conn: Connection[DictRow], name: str) -> Registration | None:
    row = conn.execute(
        """SELECT id,installation_id,app_revision,definition FROM module_installations
           WHERE id=%s AND definition->>'role'='processor' FOR SHARE""",
        (name,),
    ).fetchone()
    return registration(row) if row else None


def registration(row: DictRow) -> Registration | None:
    if row["definition"]["id"] != row["id"]:
        return None
    processor = from_definition(row["definition"])
    if processor is None:
        return None
    return Registration(processor, row["installation_id"], row["app_revision"])


def executable_registrations(db: Database) -> list[Registration]:
    """只在启动时读取离线登记。领取和交付时仍须核对同一修订。"""
    with db.connect() as conn:
        rows = conn.execute("""SELECT id,installation_id,app_revision,definition FROM module_installations
            WHERE definition->>'role'='processor' AND definition->'processor'->>'task_protocol' IS NOT NULL
            ORDER BY id""")
        return [
            entry
            for row in rows
            if (entry := registration(row)) is not None
            and entry.processor.spec.task_protocol is not None
        ]
