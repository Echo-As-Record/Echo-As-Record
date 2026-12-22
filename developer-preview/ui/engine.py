"""R1 的两个内存业务服务；调用方先验证账号、安装、授权和导出路由。"""

import re
import secrets
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as Date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .ids import new_id


class Problem(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def _require(ok: bool) -> None:
    if not ok:
        raise Problem(422, "validation-error")


def _day(value: str) -> Date:
    try:
        day = Date.fromisoformat(value)
    except (ValueError, TypeError):
        raise Problem(422, "validation-error") from None
    _require(day.isoformat() == value)
    return day


def _valid_id(key: object) -> bool:
    return isinstance(key, str) and bool(
        re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", key)
    )


def _check_rows(rows: list, report: bool, document_id: str) -> None:
    title, body = ("title", "content") if report else ("work", "notes")
    _require(isinstance(rows, list))
    seen = {document_id}
    for row in rows:
        _require(isinstance(row, dict) and set(row) == {"id", title, body})
        _require(_valid_id(row["id"]) and row["id"] not in seen)
        seen.add(row["id"])
        name, text = row[title], row[body]
        _require(isinstance(name, str) and bool(name.strip()) and len(name) <= 120)
        _require(isinstance(text, str) and len(text) <= 8192)
        _require(name.splitlines() == [name])
        _require(not re.search(r"[\ud800-\udfff]", name + text))


def _check_write(args: dict, day_key: str, rows_key: str, action: str) -> None:
    expected = {day_key, "id", "base_revision", "request_id"}
    if action == "save":
        expected.add(rows_key)
    if action == "generate":
        expected.add("timezone")
    _require(set(args) == expected and _valid_id(args["request_id"]))
    key, base = args["id"], args["base_revision"]
    _require(base is None or (isinstance(base, str) and bool(base.strip())))
    if key is None:
        _require(action == "generate" and base is None)
    else:
        _require(_valid_id(key))
    if action == "save" and key is not None:
        _check_rows(args[rows_key], day_key == "date", key)
    elif action == "generate":
        _require((key is None) == (base is None))
        zone = args["timezone"]
        _require(isinstance(zone, str) and 0 < len(zone) <= 255)
        if zone not in ("UTC", "Asia/Shanghai"):
            try:
                ZoneInfo(zone)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                raise Problem(422, "validation-error") from None
    else:
        _require(base is not None)


@dataclass
class _Job:
    task_id: str
    base: tuple
    request: tuple


@dataclass
class _Space:
    docs: dict[str, dict] = field(default_factory=dict)
    used: set[str] = field(default_factory=set)
    jobs: dict[str, _Job] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    receipts: dict[tuple, tuple[float, dict, tuple[int, dict]]] = field(default_factory=dict)

    def read(self, date: str, report: bool) -> dict:
        document = deepcopy(self.docs.get(date))
        if not report:
            return {"plan": document}
        if date in self.jobs:
            generation = {"status": "running", "task_id": self.jobs[date].task_id}
        elif date in self.failures:
            generation = {"status": "failed", "reason": self.failures[date]}
        else:
            generation = {"status": "idle"}
        return {"report": document, "generation": generation}

    def baseline(self, date: str) -> tuple:
        doc = self.docs.get(date, {})
        return doc.get("id"), doc.get("revision")

    def store(self, key: str, rows: list, day_key: str, date: str, rows_key: str) -> dict:
        old = self.docs.get(date, {})
        kept = {r["id"] for r in old.get(rows_key, [])}
        incoming = {r["id"] for r in rows}
        # 不允许借用其他文档的 ID，也不重新分配删除过的 ID。
        _require(bool(old) or key not in self.used)
        _require(self.used.isdisjoint(incoming - kept))
        now = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        doc = {
            "id": key,
            day_key: date,
            rows_key: rows,
            "created_at": old.get("created_at", now),
            "updated_at": now,
            "revision": secrets.token_hex(16),
        }
        self.docs[date] = doc
        self.used.update(incoming, [key])
        return doc

    def write(self, action, args, request, day_key, rows_key) -> tuple[int, dict]:
        now = time.monotonic()
        active = {job.request for job in self.jobs.values()}
        for k, (expires, _, _) in list(self.receipts.items()):
            if expires <= now and k not in active:
                del self.receipts[k]
        # 同一意图重试时，原操作可能已经推进了修订。先查回执，再判断基准。
        if request in self.receipts:
            _, previous, response = self.receipts[request]
            if previous != args:
                raise Problem(409, "request-id-conflict")
            return deepcopy(response)

        day, key, base = args[day_key], args["id"], args["base_revision"]
        expected = (None, None) if base is None else (key, base)
        if self.baseline(day) != expected:
            raise Problem(409, "revision-conflict")
        if action == "generate":
            if day in self.jobs:
                raise Problem(409, "generation-running")
            self.jobs[day] = _Job(new_id(), expected, request)
            response = 202, {"status": "running"}
        else:
            if action == "save":
                response = 200, self.store(key, args[rows_key], day_key, day, rows_key)
            else:
                del self.docs[day]
                response = 200, {"deleted": True}
            # 即使期间“新建 → 删除”恢复为空，旧任务也失去了写入资格。
            self.jobs.pop(day, None)
        self.failures.pop(day, None)
        self.receipts[request] = now + 86400, args, response
        return deepcopy(response)


class Engine:
    """单进程预览。所有状态转换串行提交，不启动线程、定时器或模型。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._spaces: dict[tuple, _Space] = {}

    def _space(self, user, module) -> _Space:
        key = user, module["installation_id"], module["id"]
        if key not in self._spaces:
            self._spaces[key] = _Space()
        return self._spaces[key]

    def call(self, user: str, module: dict, method: str, arguments: dict) -> tuple[int, dict]:
        report = module["id"] == "ear.daily_report.main"
        if report:
            start, end, dates, day, rows = "start_date", "end_date", "dates", "date", "items"
            methods = ("list", "get", "save", "delete", "generate")
        else:
            start, end, dates, day, rows = "since", "until", "days", "day", "tracks"
            methods = ("calendar", "open", "replace", "erase")
        if (
            module["id"] not in ("ear.daily_report.main", "demo.rehearsal.main")
            or method not in methods
        ):
            raise Problem(404, "method-not-exported")
        _require(isinstance(arguments, dict))
        with self._lock:
            space = self._space(user, module)
            if method == methods[0]:
                _require(set(arguments) == {start, end})
                left, right = arguments[start], arguments[end]
                _require(1 <= (_day(right) - _day(left)).days <= 366)
                return 200, {dates: sorted(d for d in space.docs if left <= d < right)}
            _require(day in arguments)
            _day(arguments[day])
            if method == methods[1]:
                _require(set(arguments) == {day})
                return 200, space.read(arguments[day], report)
            action = {methods[2]: "save", methods[3]: "delete"}.get(method, "generate")
            _check_write(arguments, day, rows, action)
            export = module["exports"][0]  # 两个参考应用各导出一个服务
            request = export["service"], export["version"], method, arguments["request_id"]
            return space.write(action, deepcopy(arguments), request, day, rows)

    def finish(
        self, user: str, module: dict, date: str, *, fail: bool = False, task_id: str | None = None
    ) -> dict:
        """显式回调须携带最初的 task_id；省略表示操作当前任务。"""
        if module["id"] != "ear.daily_report.main":
            raise Problem(404, "method-not-exported")
        _day(date)
        with self._lock:
            space = self._space(user, module)
            job = space.jobs.get(date)
            if job and (task_id is None or task_id == job.task_id):
                if job.base == space.baseline(date):
                    if fail:
                        space.failures[date] = "model_unavailable"
                    else:
                        items = [
                            {
                                "id": new_id(),
                                "title": "合成示例",
                                "content": f"**{date}** 完成了排练。",
                            }
                        ]
                        space.store(job.base[0] or new_id(), items, "date", date, "items")
                del space.jobs[date]
            return space.read(date, True)

    def interrupt(self, user: str, module: dict) -> None:
        with self._lock:
            space = self._space(user, module)
            space.failures.update(dict.fromkeys(space.jobs, "interrupted"))
            space.jobs.clear()
