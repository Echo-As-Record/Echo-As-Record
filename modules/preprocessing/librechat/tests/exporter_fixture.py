"""Synthetic LibreChat app and Mongo documents for the Node exporter tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ear_collect_librechat.config import REQUEST_FORMAT

UID = "111111111111111111111111"
OTHER_UID = "222222222222222222222222"
REPO = Path(__file__).resolve().parents[4]
EXPORTER = REPO / "modules/collection/librechat/scripts/librechat_export.mjs"
ROOT_PARENT = "00000000-0000-0000-0000-000000000000"

NOTES = b"alpha notes\nline two\n"
CHART = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
BIG = b"B" * 5000


def has_node() -> bool:
    return shutil.which("node") is not None


@dataclass(slots=True)
class LibreChatFixture:
    app: Path
    db: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    @property
    def uploads(self) -> Path:
        return self.app / "uploads"

    @property
    def images(self) -> Path:
        return self.app / "client" / "public" / "images"

    @property
    def db_path(self) -> Path:
        return self.app.parent / "fixture-db.json"

    def write_db(self) -> None:
        self.db_path.write_text(json.dumps(self.db), encoding="utf-8")

    def message(self, message_id: str) -> dict[str, Any]:
        return next(m for m in self.db["messages"] if m["messageId"] == message_id)

    def file(self, file_id: str) -> dict[str, Any]:
        return next(f for f in self.db["files"] if f["file_id"] == file_id)


def make_fixture(tmp: Path, *, version: str = "v0.8.9") -> LibreChatFixture:
    app = tmp / "app"
    for directory in (
        app / "uploads" / UID,
        app / "uploads" / OTHER_UID,
        app / "client" / "public" / "images" / UID,
    ):
        directory.mkdir(parents=True)
    (app / "package.json").write_text(json.dumps({"name": "LibreChat", "version": version}))
    (app / "uploads" / UID / "f1__notes.txt").write_bytes(NOTES)
    (app / "uploads" / UID / "f6__big.bin").write_bytes(BIG)
    (app / "client" / "public" / "images" / UID / "chart.png").write_bytes(CHART)
    (app / "uploads" / OTHER_UID / "secret.txt").write_bytes(b"OTHER-USERS-SECRET")
    (app / "uploads" / UID / "link.txt").symlink_to(app / "uploads" / OTHER_UID / "secret.txt")

    def conv(cid: str, user: str, created: str, updated: str, title: str) -> dict[str, Any]:
        return {
            "conversationId": cid,
            "user": user,
            "title": title,
            "endpoint": "agents",
            "agent_id": "agent_demo",
            "tags": ["t1"],
            "createdAt": created,
            "updatedAt": updated,
            "isTemporary": False,
            "isArchived": False,
            "expiredAt": None,
        }

    def msg(mid: str, cid: str, user: str, at: str, text: str, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "messageId": mid,
            "conversationId": cid,
            "user": user,
            "parentMessageId": ROOT_PARENT,
            "sender": "User",
            "text": text,
            "isCreatedByUser": True,
            "createdAt": at,
            "updatedAt": at,
        }
        return {**base, **extra}

    def file_doc(fid: str, path: str, mtype: str, size: int, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "user": UID,
            "file_id": fid,
            "conversationId": "conv-1",
            "messageId": "m1",
            "filename": fid + ".dat",
            "filepath": path,
            "bytes": size,
            "type": mtype,
            "source": "local",
            "context": "message_attachment",
            "createdAt": "2026-11-01T10:00:00.500Z",
            "updatedAt": "2026-11-01T10:00:00.500Z",
        }
        return {**base, **extra}

    db = {
        "conversations": [
            conv(
                "conv-1", UID, "2026-11-01T10:00:00.000Z", "2026-11-01T10:05:00.000Z", "合成会话 A"
            ),
            conv("conv-2", UID, "2026-10-01T08:00:00.000Z", "2026-10-01T08:01:00.000Z", "旧会话"),
            conv(
                "conv-other",
                OTHER_UID,
                "2026-11-01T09:00:00.000Z",
                "2026-11-01T09:00:00.000Z",
                "别人",
            ),
        ],
        "messages": [
            msg(
                "m1",
                "conv-1",
                UID,
                "2026-11-01T10:00:01.000Z",
                "请阅读附件 notes.txt",
                files=[
                    {
                        "file_id": "f-1",
                        "filename": "notes.txt",
                        "filepath": f"/uploads/{UID}/f1__notes.txt",
                    }
                ],
            ),
            msg(
                "m2",
                "conv-1",
                UID,
                "2026-11-01T10:00:05.000Z",
                "",
                parentMessageId="m1",
                sender="Assistant",
                isCreatedByUser=False,
                model="demo-model",
                endpoint="agents",
                updatedAt="2026-11-01T10:00:09.000Z",
                content=[
                    {"type": "think", "think": "内部思考 INNER"},
                    {"type": "text", "text": "好的，我来看看。"},
                    {
                        "type": "tool_call",
                        "tool_call": {
                            "name": "web_search",
                            "args": '{"q":"x"}',
                            "output": "R" * 50,
                        },
                    },
                    {"type": "text", "text": "附件内容是 alpha。"},
                ],
                attachments=[
                    {
                        "file_id": "f-2",
                        "filename": "chart.png",
                        "filepath": f"/images/{UID}/chart.png",
                        "type": "image/png",
                    },
                    {"type": "web_search", "web_search": {"results": ["not a file"]}},
                ],
                privateText="TOP-SECRET-PRIVATE",
                subagentTranscript={"messagesJson": "TOP-SECRET-SUBAGENT"},
            ),
            msg(
                "m3",
                "conv-1",
                UID,
                "2026-11-01T10:05:00.000Z",
                "谢谢",
                parentMessageId="m2",
                files=[
                    {"file_id": fid, "filename": fid}
                    for fid in ("f-3", "f-4", "f-5", "f-6", "f-7", "f-8")
                ],
            ),
            msg("m4", "conv-2", UID, "2026-10-01T08:00:30.000Z", "很早以前的消息"),
            msg("m-other", "conv-other", OTHER_UID, "2026-11-01T09:00:10.000Z", "OTHER-USER-TEXT"),
        ],
        "files": [
            file_doc(
                "f-1",
                f"/uploads/{UID}/f1__notes.txt",
                "text/plain; charset=utf-8",  # 媒体类型参数会被去掉
                len(NOTES),
                filename="notes.txt",
            ),
            file_doc(
                "f-2",
                f"/images/{UID}/chart.png",
                "image/png",
                len(CHART),
                filename="chart.png",
                messageId="m2",
                context="execute_code",
                status="pending",  # 预览状态不影响字节导出
            ),
            file_doc("f-3", f"s3://bucket/{UID}/x", "application/pdf", 10, source="s3"),
            file_doc("f-4", f"/uploads/{OTHER_UID}/secret.txt", "text/plain", 18, messageId="m3"),
            file_doc("f-5", f"/uploads/{UID}/link.txt", "text/plain", 18, messageId="m3"),
            file_doc("f-6", f"/uploads/{UID}/f6__big.bin", "application/octet-stream", len(BIG)),
            file_doc("f-8", f"/uploads/{UID}/gone.txt", "text/plain", 5, messageId="m3"),
            {
                **file_doc("f-7", f"/uploads/{OTHER_UID}/secret.txt", "text/plain", 18),
                "user": OTHER_UID,
            },
        ],
    }
    fixture = LibreChatFixture(app, db)
    fixture.write_db()
    return fixture


def run_exporter(
    fixture: LibreChatFixture,
    *,
    mode: str = "full",
    since: str | None = None,
    extra: Sequence[str] = (),
    user_id: str = UID,
) -> tuple[int, list[str]]:
    """运行 Node 导出器，返回 (退出码, 输出行)。"""
    request = json.dumps({"format": REQUEST_FORMAT, "mode": mode, "since": since})
    proc = subprocess.run(
        [
            "node",
            str(EXPORTER),
            "--fixture",
            str(fixture.db_path),
            "--app-dir",
            str(fixture.app),
            "--user-id",
            user_id,
            "--request-stdin",
            "--pause-ms",
            "0",
            *extra,
        ],
        input=request.encode(),
        capture_output=True,
        timeout=60,
        check=False,
        env={"PATH": os.environ["PATH"]},
    )
    return proc.returncode, proc.stdout.decode().splitlines(keepends=True)
