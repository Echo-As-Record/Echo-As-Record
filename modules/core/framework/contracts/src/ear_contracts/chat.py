"""LibreChat sequential payload validation and opt-in type declarations."""

import re
from typing import Any

from ear_contract_primitives.file_ref import FileRef

CHAT_DESCRIPTIONS = (
    ("chat_session", "聊天会话元数据"),
    ("chat_message", "聊天消息"),
    ("chat_attachment", "聊天附件"),
)
CHAT_TYPES = tuple(name for name, _ in CHAT_DESCRIPTIONS)


def validate_chat_payload(kind: str, p: dict[str, Any]) -> None:
    required_ids = ["conversation_id"]
    if kind != "chat_session":
        required_ids.append("message_id")
        if not isinstance(p.get("text"), str):
            raise ValueError("chat record requires text")
    if kind == "chat_attachment":
        required_ids.append("file_id")
        if "file_ref" in p:
            FileRef.model_validate(p["file_ref"], strict=True)
    if kind == "chat_message":
        if p.get("role") not in ("user", "assistant"):
            raise ValueError("invalid chat role")
        if "parent_message_id" in p:
            required_ids.append("parent_message_id")
    if not all(isinstance(p.get(key), str) and p[key] for key in required_ids):
        raise ValueError("missing or invalid chat identifiers")
    if kind == "chat_session":
        if "title" in p and not isinstance(p["title"], str):
            raise ValueError("invalid chat title")
        if "tags" in p and not (
            isinstance(p["tags"], list) and all(isinstance(tag, str) for tag in p["tags"])
        ):
            raise ValueError("invalid chat tags")
    if "revision" in p and (type(p["revision"]) is not int or p["revision"] < 1):
        raise ValueError("invalid chat revision")
    if "content_sha256" in p and not (
        isinstance(p["content_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", p["content_sha256"])
    ):
        raise ValueError("invalid chat digest")
