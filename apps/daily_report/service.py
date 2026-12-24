"""ear.reports 1.0：应用独立持有文档、生成任务和回执。"""

import asyncio
import json
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apps.daily_report.selection import select_items, window
from apps.daily_report.store import Job, Reports, signature
from dated_documents import check, day, identifier
from tenon_rpc import Frame, Link, Rejected, connect


class DailyReport:
    def __init__(self, link: Link, store: Reports, proof: str):
        self.link = link
        self.store = store
        self.proof = proof
        self.jobs: set[asyncio.Task[None]] = set()

    async def handle(self, i: int, params: Frame) -> Frame:
        binding = self.link.binding
        method = params["method"]
        if (
            not binding
            or params["caller"]["module"] != "ear.core.main"
            or params["service"] != "ear.reports"
            or params["version"] != "1.0"
            or set(params["arguments"]) != {"user_context"}
        ):
            raise Rejected("permission-denied")
        context = params["arguments"]["user_context"]
        resolved = await self.link.call(
            binding, "resolve", {"user_context": context, "proof": self.proof}, parent=i
        )
        subject = resolved["subject"]
        args = resolved["input"]
        try:
            routes = [
                (key, call)
                for key, call in self.store.page["calls"].items()
                if call["method"] == method
            ]
            check(len(routes) == 1)
            slot, call = routes[0]
            write = slot not in ("index", "load")
            check(
                set(args)
                == set(call["arguments"]) | ({"request_id"} if write else set())
            )
            if slot == "index":
                return {"status": 200, "body": self.store.dates(subject, args)}
            stamp = day(args["date"])
            if slot == "load":
                return {"status": 200, "body": self.store.get(subject, str(stamp))}
            identifier(args["request_id"])
            if slot in ("save", "delete"):
                body = self.store.save(
                    subject, slot, args, signature(slot, args), args.get("items", [])
                )
                return {"status": 200, "body": body}
            check(slot == "generate")
            zone = ZoneInfo(args["timezone"])
            start, end = window(stamp, zone)
            if (
                len(self.jobs) >= 8
                and self.store.repeat(
                    subject, args["request_id"], signature(slot, args)
                )
                is None
            ):
                raise Rejected("overloaded")
            receipt, job = self.store.accept(subject, args)
            if job:
                try:
                    grant = await self.link.call(
                        binding,
                        "begin_task",
                        {
                            "user_context": context,
                            "task_id": job.task_id,
                            "start": start,
                            "end": end,
                        },
                        parent=i,
                    )
                    token = grant["task_context"]
                except asyncio.CancelledError:
                    self.store.fail(job, "interrupted")
                    raise
                except Rejected, KeyError, OSError:
                    self.store.fail(job, "access-unavailable")
                else:
                    task = asyncio.create_task(
                        self.generate(binding, token, job, zone, start, end)
                    )
                    self.jobs.add(task)
                    task.add_done_callback(self.completed)
            return {
                "status": 202 if receipt.get("status") == "running" else 200,
                "body": receipt,
            }
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            ZoneInfoNotFoundError,
        ):
            raise Rejected("invalid-input") from None

    def completed(self, task: asyncio.Task[None]) -> None:
        self.jobs.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.link.stopping.set()

    async def generate(
        self, binding: str, token: str, job: Job, zone: ZoneInfo, start: str, end: str
    ) -> None:
        # 原 invoke 可以结束；独立任务只拥有这一轮临时资格，不延长原交互上下文。
        auth = {"user_context": token, "task_id": job.task_id}
        consumed = False
        try:
            async with asyncio.timeout(90):
                records: list[Frame] = []
                query: Frame = {"start": start, "end": end, "order": "asc", "limit": 10}
                seen: set[str] = set()
                size = 0
                while self.store.current(job):
                    try:
                        page = await self.link.call(
                            binding, "read_records", {**auth, "filter": query}
                        )
                    except Rejected as e:
                        if e.kind != "input-too-large" or query["limit"] == 1:
                            raise
                        query["limit"] = max(1, query["limit"] // 2)
                        continue
                    for row in page["items"]:
                        size += len(row["content"].encode())
                        records.append(
                            {
                                k: row[k]
                                for k in (
                                    "id",
                                    "raw_data_id",
                                    "type",
                                    "content",
                                    "evidence",
                                    "started_at",
                                )
                            }
                        )
                    if len(records) > 4096 or size > 8 * 1024 * 1024:
                        raise Rejected("input-too-large")
                    cursor = page["next_cursor"]
                    if cursor is None:
                        break
                    if not page["items"] or cursor in seen:
                        raise Rejected("invalid-result")
                    seen.add(cursor)
                    query["cursor"] = cursor
                if not self.store.current(job):
                    return
                items = await asyncio.to_thread(select_items, records, zone)
                if not items:
                    self.store.fail(job, "no-records")
                    return
                if not self.store.current(job):
                    return
                permitted = await self.link.call(binding, "end_task", auth)
                if (
                    permitted.get("accepted") is not True
                    or self.link.binding != binding
                    or self.link.stopping.is_set()
                ):
                    raise Rejected("permission-denied")
                consumed = True
                self.store.commit(job, items)
        except asyncio.CancelledError:
            self.store.fail(job, "interrupted")
            raise
        except TimeoutError:
            self.store.fail(job, "timeout")
        except Rejected as exc:
            reason = {
                "permission-denied": "access-unavailable",
                "input-too-large": "input-too-large",
                "interrupted": "interrupted",
            }.get(exc.kind, "generation-failed")
            self.store.fail(job, reason)
        except OSError, ValueError, TypeError, KeyError, sqlite3.Error, OverflowError:
            self.store.fail(job, "generation-failed")
        finally:
            # 成功时 end_task 已消费资格；其他终态尽早释放，断线时由 Core 过期清理。
            if (
                not consumed
                and self.link.binding == binding
                and not self.link.stopping.is_set()
            ):
                try:
                    await self.link.call(binding, "release_task", auth)
                except Rejected, OSError:
                    pass

    async def close(self) -> None:
        for task in list(self.jobs):
            task.cancel()
        await asyncio.gather(*self.jobs, return_exceptions=True)
        self.store.interrupt()
        self.store.db.close()


async def main() -> None:
    link = await connect("ear.context", "ear.core.main")
    page = json.loads(Path("report.page.json").read_bytes())
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    app: DailyReport | None = None

    async def start(_: Frame) -> None:
        nonlocal app
        store = Reports(Path(link.resources["data"]) / "documents.sqlite3", page)
        app = DailyReport(link, store, proof)

    async def invoke(i: int, params: Frame) -> Frame:
        if app is None:
            raise Rejected("service-unavailable")
        return await app.handle(i, params)

    async def close() -> None:
        if app:
            await app.close()

    await link.run(
        "ear.daily_report.main", "0.2.0", start, invoke, link.stopping.wait, close
    )


if __name__ == "__main__":
    asyncio.run(main())
