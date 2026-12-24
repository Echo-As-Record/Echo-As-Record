"""日报与生成令牌使用同一个应用私有 SQLite。没有后台授权、令牌或记录正文快照落盘。"""

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid7

from src.tenon_rpc import Frame, Rejected

from .dated_documents import Documents, check, day, identifier


@dataclass(frozen=True)
class Job:
    subject: str
    stamp: str
    task_id: str
    document_id: str | None
    base_revision: str | None


def signature(slot: str, args: Frame) -> str:
    return hashlib.sha256(json.dumps([slot, args], sort_keys=True).encode()).hexdigest()


class Reports(Documents):
    def __init__(self, path: Path, page: Frame):
        super().__init__(path, page)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS generations(
                subject TEXT NOT NULL,day TEXT NOT NULL,task_id TEXT NOT NULL UNIQUE,
                reason TEXT,PRIMARY KEY(subject,day))""")
            # 前提：部署方确保此数据目录只有一个有效写者。异常中断后不自行续跑。
            self.interrupt()

    def interrupt(self) -> None:
        with self.db:
            self.db.execute(
                "UPDATE generations SET reason='interrupted' WHERE reason IS NULL"
            )

    def get(self, subject: str, stamp: str) -> Frame:
        row = self.db.execute(
            "SELECT task_id,reason FROM generations WHERE subject=? AND day=?",
            (subject, stamp),
        ).fetchone()
        state: Frame = {"status": "idle"}
        if row:
            state = (
                {"status": "running", "task_id": row[0]}
                if row[1] is None
                else {"status": "failed", "reason": row[1]}
            )
        return {"report": self.load(subject, stamp), "generation": state}

    def dates(self, subject: str, args: Frame) -> Frame:
        start, end = day(args["start_date"]), day(args["end_date"])
        check(0 < (end - start).days <= 366)
        rows = self.db.execute(
            "SELECT day FROM docs WHERE subject=? AND day>=? AND day<? ORDER BY day",
            (subject, str(start), str(end)),
        )
        return {"dates": [r[0] for r in rows]}

    def after_manual_write(self, subject: str, stamp: str) -> None:
        self.db.execute(
            "DELETE FROM generations WHERE subject=? AND day=?", (subject, stamp)
        )

    def accept(self, subject: str, args: Frame) -> tuple[Frame, Job | None]:
        stamp = args["date"]
        digest = signature("generate", args)
        request = identifier(args["request_id"])
        with self.db:
            self.db.execute("DELETE FROM receipts WHERE expires<=?", (time.time(),))
            saved = self.repeat(subject, request, digest)
            if saved is not None:
                # E 的同步生成回执也可能在升级后仍有效，原样返回，不再计算。
                return saved, None
            if self.db.execute(
                "SELECT 1 FROM generations WHERE subject=? AND day=? AND reason IS NULL",
                (subject, stamp),
            ).fetchone():
                raise Rejected("generation-running")
            previous = self.load(subject, stamp)
            expected = (
                (previous["id"], previous["revision"]) if previous else (None, None)
            )
            if (args["id"], args["base_revision"]) != expected:
                raise Rejected("revision-conflict")
            job = Job(subject, stamp, str(uuid7()), *expected)
            receipt = {"status": "running", "task_id": job.task_id}
            self.db.execute(
                "INSERT OR REPLACE INTO generations(subject,day,task_id,reason) VALUES(?,?,?,NULL)",
                (subject, stamp, job.task_id),
            )
            self.db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?)",
                (
                    subject,
                    request,
                    digest,
                    json.dumps(receipt),
                    int(time.time()) + 86401,
                ),
            )
            return receipt, job

    def current(self, job: Job) -> bool:
        return (
            self.db.execute(
                "SELECT 1 FROM generations WHERE subject=? AND day=? AND task_id=? AND reason IS NULL",
                (job.subject, job.stamp, job.task_id),
            ).fetchone()
            is not None
        )

    def fail(self, job: Job, reason: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE generations SET reason=? WHERE subject=? AND day=? AND task_id=? AND reason IS NULL",
                (reason, job.subject, job.stamp, job.task_id),
            )

    def commit(self, job: Job, items: list[Frame]) -> bool:
        check(bool(items))
        with self.db:
            # 原子消费本轮令牌，而非只比较 null 修订，防止无文档→创建→删除后被旧任务复活。
            taken = self.db.execute(
                "DELETE FROM generations WHERE subject=? AND day=? AND task_id=? AND reason IS NULL",
                (job.subject, job.stamp, job.task_id),
            )
            if taken.rowcount != 1:
                return False
            previous = self.load(job.subject, job.stamp)
            actual = (
                (previous["id"], previous["revision"]) if previous else (None, None)
            )
            if actual != (job.document_id, job.base_revision):
                return False
            self.write_document(
                job.subject, "generate", {"date": job.stamp}, items, previous
            )
            return True
