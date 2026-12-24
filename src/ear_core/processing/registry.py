"""离线登记的处理器与两个过渡运行适配器。这里只读安装快照，不加载第三方代码。"""

import hashlib
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from ..raw_data.models import RawData
from .declarations import DeclaredProcessor, ProcessorSpec, parse_processor
from .grants import atoms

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
    stream_service: str | None = None

    @property
    def service(self) -> str:
        return self.spec.service

    def matches(self, raw: RawData) -> bool:
        return self.spec.matches(raw)


def _bundled(name: str) -> DeclaredProcessor:
    # 仅随 Core 交付的两个兼容清单；不扫描外部模块目录，不执行包内代码。
    path = Path(__file__).resolve().parents[3] / "modules" / name / "package.toml"
    return parse_processor(tomllib.loads(path.read_text(encoding="utf-8")))


DIALOGUE = _bundled("conversation")
TRANSCRIPTION = _bundled("speech")
# v4 的旧开关没有保存输入范围，不能让换过的清单静默扩大历史授权。
# 只允许升级前的两个固定身份和原范围。变更这些适配器须先显式迁移旧授权。
if (
    (DIALOGUE.id, DIALOGUE.version, DIALOGUE.spec.service, DIALOGUE.spec.version)
    != ("demo.conversation.main", "0.1.0", "demo.processor", "1.0")
    or atoms(DIALOGUE.spec) != {("agent_conversation", "demo.conversation.v1", "*")}
    or (
        TRANSCRIPTION.id,
        TRANSCRIPTION.version,
        TRANSCRIPTION.spec.service,
        TRANSCRIPTION.spec.version,
    )
    != ("demo.speech.main", "0.1.0", "demo.speech", "1.0")
    or atoms(TRANSCRIPTION.spec)
    != {("audio", "-", "audio/mp4"), ("audio", "-", "audio/wav")}
):
    raise ValueError(
        "legacy processor coverage changed; explicit policy migration required"
    )
CONVERSATION = Processor(DIALOGUE.id, DIALOGUE.version, DIALOGUE.spec)
SPEECH = Processor(
    TRANSCRIPTION.id, TRANSCRIPTION.version, TRANSCRIPTION.spec, "ear.speech_input"
)
# 仅此处列出兼容执行器；通用执行器根据离线登记快照分配。
ADAPTERS = {p.id: p for p in (CONVERSATION, SPEECH)}
RETIRED = ("demo.audio.main", "demo.segments.main")


def from_definition(definition: dict[str, Any]) -> Processor | None:
    if definition.get("role") != "processor":
        return None
    name = definition["id"]
    if name in RETIRED:
        return None
    if name in ADAPTERS:
        fixed = ADAPTERS[name]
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
            WHERE definition->>'role'='processor' AND definition->'processor'->>'task_protocol'='1.0'
            ORDER BY id""")
        return [
            entry
            for row in rows
            if (entry := registration(row)) is not None
            and entry.processor.id not in ADAPTERS
            and entry.processor.spec.task_protocol == "1.0"
        ]
