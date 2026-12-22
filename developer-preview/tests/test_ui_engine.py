"""R1 业务层：不接入网络、网关或真实模型。"""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
from uuid import UUID

from ui.engine import Engine, Problem

EXAMPLES = Path(__file__).resolve().parents[1] / "ui" / "examples"
REPORT, PLAN = json.loads((EXAMPLES / "catalog.json").read_text("utf-8"))["modules"]
CALLS = {c["id"]: c for c in json.loads((EXAMPLES / "calls.json").read_text("utf-8"))}
DAY = "2026-12-21"
NEXT = "2026-12-22"


def uid(i: int) -> str:
    return f"019b4210-7d32-7000-8000-{i:012d}"


def create(i=1, date=DAY) -> dict:
    return {
        "date": date,
        "id": uid(i),
        "base_revision": None,
        "items": [{"id": uid(i + 1), "title": "合成标题", "content": "**草稿**\r\n🍵"}],
        "request_id": uid(i + 2),
    }


def base(doc, i):
    return {
        "date": doc["date"],
        "id": doc["id"],
        "base_revision": doc["revision"],
        "request_id": uid(i),
    }


def generate(i, date=DAY):
    return {
        "date": date,
        "id": None,
        "base_revision": None,
        "timezone": "UTC",
        "request_id": uid(i),
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.engine = Engine()

    def invoke(self, method, args, user="alpha", module=REPORT):
        return self.engine.call(user, module, method, args)

    def read(self, date=DAY, user="alpha", module=REPORT):
        return self.invoke("get", {"date": date}, user, module)[1]

    def finish(self, **kwargs):
        return self.engine.finish("alpha", REPORT, DAY, **kwargs)

    def reject(self, method, args, status=422, code="validation-error", module=REPORT):
        with self.assertRaises(Problem) as error:
            self.invoke(method, args, module=module)
        self.assertEqual((error.exception.status, error.exception.code), (status, code))

    def test_both_document_contracts(self):
        for name, module, field, obj in [
            ("report", REPORT, "items", "report"),
            ("rehearsal", PLAN, "tracks", "plan"),
        ]:

            def run(slot, name=name, module=module, **changes):
                req = CALLS[name + "." + slot]["request"]
                code, result = self.invoke(req["method"], req["arguments"] | changes, module=module)
                self.assertEqual(code, 200)
                return result

            self.assertIsNone(run("load")[obj])
            before = CALLS[name + ".load"]["response"][obj]
            first = run("save", base_revision=None, request_id=uid(10), **{field: before[field]})
            updated = run("save", base_revision=first["revision"])
            self.assertEqual(updated["created_at"], first["created_at"])
            self.assertEqual(updated["id"], first["id"])
            self.assertNotEqual(updated["revision"], first["revision"])
            self.assertEqual(updated[field], CALLS[name + ".save"]["response"][field])
            self.assertEqual(run("load")[obj], updated)
            self.assertEqual(run("index"), CALLS[name + ".index"]["response"])
            self.assertEqual(run("delete", base_revision=updated["revision"]), {"deleted": True})
            self.assertIsNone(run("load")[obj])

    def test_partitioned_and_owned_ids(self):
        other = REPORT | {"installation_id": uid(80)}
        a = self.invoke("save", create())[1]
        self.assertIsNone(self.read(user="beta")["report"])
        self.assertIsNone(self.read(module=other)["report"])
        self.assertEqual(self.read(module=REPORT | {"app_revision": "new"})["report"], a)
        for user, m in [("beta", REPORT), ("alpha", other)]:
            b = self.invoke("save", create() | {"items": []}, user, m)[1]
            self.assertNotEqual(a["revision"], b["revision"])
        self.assertEqual(self.read()["report"], a)
        self.reject("save", create(11, NEXT) | {"items": a["items"]})
        self.reject("save", create(11, NEXT) | {"id": a["id"]})
        self.reject("save", create(11, NEXT) | {"id": a["items"][0]["id"]})
        self.assertIsNone(self.read(NEXT)["report"])

    def test_stale_writes_and_deleted_ids(self):
        doc = self.invoke("save", create())[1]
        self.reject("save", create(5), 409, "revision-conflict")
        self.reject("save", base(doc, 7) | {"items": [], "id": uid(6)}, 409, "revision-conflict")
        empty = self.invoke("save", base(doc, 6) | {"items": []})[1]
        self.assertEqual(empty["items"], [])
        self.reject("save", base(empty, 9) | {"items": doc["items"]})
        self.reject("delete", base(doc, 8), 409, "revision-conflict")
        remove = base(empty, 10)
        self.invoke("delete", remove)
        self.reject("save", create() | {"request_id": uid(11), "items": []})
        second = self.invoke("save", create(21))[1]
        self.assertEqual(self.invoke("delete", remove), (200, {"deleted": True}))
        self.reject("delete", base(empty, 12), 409, "revision-conflict")
        self.assertEqual(self.read()["report"], second)

    def test_replay_is_original_snapshot_not_a_write(self):
        args = create()
        original = self.invoke("save", args)[1]
        current = self.invoke("save", base(original, 44) | {"items": []})[1]
        reorder = dict(reversed(list(args.items())))
        self.assertEqual(self.invoke("save", reorder)[1], original)
        original["items"].clear()
        args["items"][0]["content"] = "本地修改"
        self.reject("save", args, 409, "request-id-conflict")
        self.assertEqual(self.invoke("save", create())[1]["items"], create()["items"])
        self.assertEqual(self.read()["report"], current)

    def test_window_retains_live_generation(self):
        with patch("ui.engine.time.monotonic", return_value=10) as clock:
            saved = self.invoke("save", create())[1]
            self.invoke("generate", generate(61, NEXT))
            clock.return_value += 86399
            self.assertEqual(self.invoke("save", create())[1], saved)
            clock.return_value += 2
            self.reject("save", create(), 409, "revision-conflict")
            self.assertEqual(
                self.invoke("generate", generate(61, NEXT)), (202, {"status": "running"})
            )
            self.reject("generate", generate(61), 409, "request-id-conflict")

    def test_generation_and_regeneration(self):
        accepted = self.invoke("generate", generate(40))
        self.assertEqual(accepted, (202, {"status": "running"}))
        task = self.read()["generation"]["task_id"]
        self.reject("generate", generate(41), 409, "generation-running")
        original = self.finish(task_id=task)["report"]
        self.assertEqual(UUID(original["id"]).version, 7)
        self.assertEqual(UUID(original["items"][0]["id"]).version, 7)
        self.assertEqual(self.invoke("generate", generate(40)), accepted)
        self.assertEqual(self.read()["generation"], {"status": "idle"})
        self.invoke("generate", base(original, 42) | {"timezone": "Asia/Shanghai"})
        failed = self.finish(fail=True)
        self.assertEqual(failed["report"], original)
        self.assertEqual(failed["generation"]["status"], "failed")
        self.invoke("generate", base(original, 43) | {"timezone": "UTC"})
        latest = self.finish()["report"]
        self.assertEqual(latest["id"], original["id"])
        self.assertEqual(latest["created_at"], original["created_at"])
        self.assertNotEqual(latest["items"][0]["id"], original["items"][0]["id"])
        self.assertNotEqual(latest["revision"], original["revision"])

    def test_aba_and_stale_completion_cannot_end_new_job(self):
        self.invoke("generate", generate(77))
        old = self.read()["generation"]["task_id"]
        manual = self.invoke("save", create())[1]
        self.invoke("delete", base(manual, 78))
        self.assertIsNone(self.finish(task_id=old)["report"])
        self.invoke("generate", generate(79))
        active = self.read()
        for failed in (True, False):
            self.assertEqual(self.finish(task_id=old, fail=failed), active)
        doc = self.finish(task_id=active["generation"]["task_id"])["report"]
        self.invoke("generate", base(doc, 80) | {"timezone": "UTC"})
        pending = self.read()["generation"]["task_id"]
        updated = self.invoke("save", base(doc, 81) | {"items": []})[1]
        self.assertEqual(self.finish(task_id=pending)["report"], updated)
        self.invoke("generate", base(updated, 82) | {"timezone": "UTC"})
        self.invoke("delete", base(updated, 83))
        self.assertIsNone(self.finish()["report"])

    def test_interrupt_all_and_only_matching_jobs(self):
        old = self.invoke("save", create())[1]
        self.invoke("generate", base(old, 10) | {"timezone": "UTC"})
        task = self.read()["generation"]["task_id"]
        self.invoke("generate", generate(11, NEXT))
        self.invoke("generate", generate(12), user="beta")
        other = REPORT | {"installation_id": uid(80)}
        self.invoke("generate", generate(12), module=other)
        self.engine.interrupt("alpha", REPORT)
        self.assertEqual(self.finish(task_id=task)["report"], old)
        for day in (DAY, NEXT):
            self.assertEqual(
                self.read(day)["generation"], {"status": "failed", "reason": "interrupted"}
            )
        self.assertEqual(self.read(user="beta")["generation"]["status"], "running")
        self.assertEqual(self.read(module=other)["generation"]["status"], "running")

    def test_same_and_competing_requests(self):
        gate = Barrier(4)

        def save(args):
            gate.wait(timeout=10)
            try:
                return self.invoke("save", args)
            except Problem as error:
                return error.status, error.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(save, [create(), create(), create(91), create(91)]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[2], results[3])
        self.assertCountEqual(
            [results[0], results[2]], [(200, self.read()["report"]), (409, "revision-conflict")]
        )

    def test_index_and_day_bounds(self):
        self.invoke("save", create(5, NEXT))
        self.invoke("save", create())
        self.assertEqual(
            self.invoke("list", {"start_date": DAY, "end_date": NEXT})[1], {"dates": [DAY]}
        )
        self.assertEqual(
            self.invoke("list", {"start_date": DAY, "end_date": "2027-12-22"})[1],
            {"dates": [DAY, NEXT]},
        )
        for end in (DAY, "2026-01-01", "2027-12-23"):
            self.reject("list", {"start_date": DAY, "end_date": end})
        for bad in (None, 1, False, [], {}, "2026-02-29", "20261221", "2026-W10-2"):
            self.reject("get", {"date": bad})
        self.reject("get", {"date": DAY, "user_id": "beta"})
        self.reject("generate", generate(9), 404, "method-not-exported", PLAN)

    def test_reject_malformed_writes_without_side_effects(self):
        row = create()["items"][0]
        for change in (
            {"request_id": None},
            {"request_id": uid(55).replace("-7000", "-4000")},
            {"items": None},
            {"items": [row, row]},
            {"items": [None]},
            {"id": None},
            {"items": [row | {"id": uid(1)}]},
            {"base_revision": False},
        ):
            self.reject("save", create() | change)
        for bad in (
            {"title": "  "},
            {"title": "a\n"},
            {"title": "a" * 121},
            {"content": "b" * 8193},
            {"content": 1},
            {"content": "\ud800"},
            {"id": []},
            {"unknown": True},
        ):
            self.reject("save", create() | {"items": [row | bad]})
        for zone in (None, {}, "Not a timezone", "../demo"):
            self.reject("generate", generate(90) | {"timezone": zone})
        bad = deepcopy(generate(91))
        del bad["id"]
        self.reject("generate", bad)
        self.reject("generate", generate(91) | {"id": uid(8)})
        self.reject("delete", generate(91))
        self.assertIsNone(self.read()["report"])
        self.assertEqual(self.invoke("save", create())[0], 200)
