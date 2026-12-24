"""供日期型应用装配进各自包内的 SQLite 文档操作，不是 Core 数据服务。"""

import json
import sqlite3
import time
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid7

from src.tenon_rpc import Frame, Rejected


def day(value: str) -> date:
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError
    return result


def identifier(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError
    parsed = UUID(value)
    if parsed.version != 7 or str(parsed) != value:
        raise ValueError
    return value


def check(ok: bool) -> None:
    if not ok:
        raise Rejected("invalid-input")


class Documents:
    def __init__(self, path: Path, page: Frame):
        self.page = page
        self.doc = page["document"]["source"].split(".")[-1]
        self.field = page["document"]["list_field"]
        self.date_key = next(iter(page["calls"]["load"]["arguments"]))
        self.layout = page["content"][0]["content"][0]
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS docs(subject TEXT, day TEXT, body TEXT NOT NULL, PRIMARY KEY(subject,day));
        CREATE TABLE IF NOT EXISTS identities(subject TEXT, id TEXT, PRIMARY KEY(subject,id));
        CREATE TABLE IF NOT EXISTS receipts(subject TEXT, request_id TEXT, digest TEXT, response TEXT, expires INTEGER, PRIMARY KEY(subject,request_id));
        """)

    def load(self, subject: str, stamp: str) -> Frame | None:
        found = self.db.execute(
            "SELECT body FROM docs WHERE subject=? AND day=?", (subject, stamp)
        ).fetchone()
        return json.loads(found[0]) if found else None

    def repeat(self, subject: str, key: str, digest: str) -> Frame | None:
        row = self.db.execute(
            "SELECT digest,response FROM receipts WHERE subject=? AND request_id=? AND expires>?",
            (subject, key, time.time()),
        ).fetchone()
        if row is None:
            return None
        if row[0] != digest:
            raise Rejected("request-conflict")
        return json.loads(row[1])

    def validate(self, rows: list[Frame]) -> None:
        if type(rows) is not list or len(rows) > 100:
            raise Rejected("invalid-input")
        keys: set[str] = set()
        key = self.layout.get("key", "id")
        for row in rows:
            check(type(row) is dict and len(row) == len(self.layout["edit"]) + 1)
            keys.add(identifier(row[key]))
            for field in self.layout["edit"]:
                text = row[field["bind"].split(".")[1]]
                check(
                    isinstance(text, str)
                    and len(text) <= field["max_chars"]
                    and (not field["required"] or bool(text.strip()))
                    and (field["multiline"] or not text or text.splitlines() == [text])
                )
        check(len(keys) == len(rows))

    def save(
        self, subject: str, slot: str, args: Frame, digest: str, rows: list[Frame]
    ) -> Frame:
        stamp = args[self.date_key]
        request = args["request_id"]
        with self.db:
            self.db.execute("DELETE FROM receipts WHERE expires<=?", (time.time(),))
            cached = self.repeat(subject, request, digest)
            if cached is not None:
                return cached
            old = self.load(subject, stamp)
            if old and (old["id"], old["revision"]) != (
                args["id"],
                args["base_revision"],
            ):
                raise Rejected("revision-conflict")
            if not old and (args["base_revision"] is not None or slot == "delete"):
                raise Rejected("revision-conflict")
            body = self.write_document(subject, slot, args, rows, old)
            self.after_manual_write(subject, stamp)
            self.db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?)",
                (subject, request, digest, json.dumps(body), int(time.time()) + 86401),
            )
            return body

    def after_manual_write(self, subject: str, stamp: str) -> None:
        """在手动写入的事务中作废应用自己的旧任务。"""

    def write_document(
        self, subject: str, slot: str, args: Frame, rows: list[Frame], old: Frame | None
    ) -> Frame:
        stamp = args[self.date_key]
        if slot == "delete":
            self.db.execute(
                "DELETE FROM docs WHERE subject=? AND day=?", (subject, stamp)
            )
            body = {"deleted": True}
        else:
            self.validate(rows)
            doc_id = (
                old["id"]
                if old
                else str(uuid7())
                if slot == "generate"
                else identifier(args["id"])
            )
            key = self.layout.get("key", "id")
            known: set[str] = {r[key] for r in old[self.field]} if old else set()
            ids = [r[key] for r in rows if r[key] not in known]
            if not old:
                ids.append(doc_id)
            try:
                self.db.executemany(
                    "INSERT INTO identities VALUES (?,?)",
                    [(subject, item) for item in ids],
                )
            except sqlite3.IntegrityError:
                raise Rejected("revision-conflict") from None
            now = (
                datetime.now(UTC)
                .isoformat(timespec="microseconds")
                .replace("+00:00", "Z")
            )
            body = {
                "id": doc_id,
                "revision": str(uuid7()),
                self.date_key: stamp,
                self.field: rows,
                "created_at": old["created_at"] if old else now,
                "updated_at": now,
            }
            self.db.execute(
                "INSERT OR REPLACE INTO docs VALUES(?,?,?)",
                (subject, stamp, json.dumps(body)),
            )
        return body
