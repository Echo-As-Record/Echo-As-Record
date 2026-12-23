"""只用于联调的独立 App。业务数据在模块私有 SQLite，Core 不认识文档字段。"""

import asyncio
import hashlib
import json
import sqlite3
import time
import tomllib
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from pathlib import Path
from uuid import UUID, uuid7
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tenon_rpc import Frame, Link, Rejected, connect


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
            if not old and (
                args["base_revision"] is not None
                or slot == "delete"
                or (slot == "generate" and args["id"] is not None)
            ):
                raise Rejected("revision-conflict")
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
            self.db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?)",
                (subject, request, digest, json.dumps(body), int(time.time()) + 86400),
            )
            return body

    async def invoke(
        self,
        link: Link,
        binding: str,
        parent: int,
        context: str,
        subject: str,
        params: Frame,
        args: Frame,
    ) -> Frame:
        slots = [
            k
            for k, v in self.page["calls"].items()
            if all(v[x] == params[x] for x in ("service", "version", "method"))
        ]
        check(len(slots) == 1)
        slot = slots[0]
        mapping = self.page["calls"][slot]["arguments"]
        check(
            set(args)
            == set(mapping)
            | ({"request_id"} if slot not in ("index", "load") else set())
        )
        if slot == "index":
            bounds = {v: day(args[k]) for k, v in mapping.items()}
            start, end = bounds["view.start_date"], bounds["view.end_date"]
            check(0 < (end - start).days <= 366)
            dates = self.db.execute(
                "SELECT day FROM docs WHERE subject=? AND day>=? AND day<? ORDER BY day",
                (subject, str(start), str(end)),
            )
            return {
                self.page["filters"][0]["marks"].split(".")[-1]: [r[0] for r in dates]
            }
        stamp = day(args[self.date_key])
        if slot == "load":
            result = {self.doc: self.load(subject, str(stamp))}
            if "generate" in self.page["calls"]:
                result["generation"] = {"status": "idle"}
            return result
        digest = hashlib.sha256(
            json.dumps([slot, args], sort_keys=True).encode()
        ).hexdigest()
        saved = self.repeat(subject, identifier(args["request_id"]), digest)
        if saved is not None:
            return saved
        rows = args.get(self.field, [])
        if slot == "generate":
            # 仅验证获准读取和受限合成。不是模型生成或无人值守任务。
            zone = ZoneInfo(args["timezone"])
            start = datetime.combine(stamp, day_time.min, zone)
            end = datetime.combine(stamp + timedelta(days=1), day_time.min, zone)
            query = {"start": start.isoformat(), "end": end.isoformat(), "limit": 5}
            records = await link.call(
                binding,
                "read_records",
                {"user_context": context, "filter": query},
                parent=parent,
            )
            if not records["items"]:
                raise Rejected("invalid-input")
            rows = [
                {
                    "id": str(uuid7()),
                    "title": "记录摘录",
                    "content": r["content"][:8192],
                }
                for r in records["items"]
            ]
        return self.save(subject, slot, args, digest, rows)


async def main() -> None:
    manifest = tomllib.loads(Path("package.toml").read_text(encoding="utf-8"))
    module = manifest["modules"][0]
    page = json.loads(
        Path(module["extensions"]["ear"]["app"]["ui"]["default"]).read_bytes()
    )
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    name = (
        f"{manifest['package']['namespace']}.{manifest['package']['id']}.{module['id']}"
    )
    link = await connect("ear.context", "ear.core.main")
    docs: Documents

    async def start(_: Frame) -> None:
        nonlocal docs
        docs = Documents(Path(link.resources["data"]) / "documents.sqlite3", page)

    async def handle(i: int, params: Frame) -> Frame:
        binding = link.binding
        if (
            not binding
            or params["caller"]["module"] != "ear.core.main"
            or set(params["arguments"]) != {"user_context"}
        ):
            raise Rejected("permission-denied")
        context = params["arguments"]["user_context"]
        resolved = await link.call(
            binding, "resolve", {"user_context": context, "proof": proof}, parent=i
        )
        try:
            body = await docs.invoke(
                link,
                binding,
                i,
                context,
                resolved["subject"],
                params,
                resolved["input"],
            )
        except (
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            OverflowError,
            ZoneInfoNotFoundError,
        ):
            raise Rejected("invalid-input") from None
        return {"status": 200, "body": body}

    await link.run(name, module["version"], start, handle, link.stopping.wait)


if __name__ == "__main__":
    asyncio.run(main())
