"""日报私有状态、合成摘录与异步权限边界。"""

import asyncio
import json
import time
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7
from zoneinfo import ZoneInfo

from modules.daily_report.dated_documents import Documents
from modules.daily_report.report_demo import render
from modules.daily_report.selection import select_items, window
from modules.daily_report.store import Reports, signature
from src.ear_core.gateway.calls import Context, Gateway
from src.ear_core.modules.catalog import lookup
from src.ear_core.modules.installation import publish, stage
from src.ear_core.modules.models import AppCall, Needs
from src.tenon_rpc import Frame, Link, Rejected
from tests.test_raw_api import UploadCase

REPORT = Path(__file__).resolve().parents[1] / "modules/daily_report"
PAGE = json.loads((REPORT / "report.page.json").read_bytes())
DAY = "2026-12-21"
USER = "test"


def item(text: str) -> Frame:
    return {"id": str(uuid7()), "title": "合成标题", "content": text}


def request(old: Frame | None = None) -> Frame:
    return {
        "date": DAY,
        "id": old["id"] if old else None,
        "base_revision": old["revision"] if old else None,
        "timezone": "Asia/Shanghai",
        "request_id": str(uuid7()),
    }


class StoreTest(TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "reports.sqlite3"
        self.db = Reports(self.path, PAGE)
        self.addCleanup(self.db.db.close)

    def manual(self, old: Frame | None = None) -> Frame:
        args = request(old)
        args.pop("timezone")
        if not old:
            args["id"] = str(uuid7())
        args["items"] = [item("人工内容")]
        return self.db.save(USER, "save", args, signature("save", args), args["items"])

    def test_get_is_read_only_and_success_keeps_identity(self) -> None:
        self.assertEqual(
            self.db.get(USER, DAY), {"report": None, "generation": {"status": "idle"}}
        )
        old = self.manual()
        args = request(old)
        receipt, job = self.db.accept(USER, args)
        assert job
        self.assertEqual(self.db.get(USER, DAY), {"report": old, "generation": receipt})
        self.assertEqual(
            self.db.accept(USER, dict(reversed(list(args.items())))), (receipt, None)
        )
        with self.assertRaises(Rejected) as error:
            self.db.accept(USER, request(old))
        self.assertEqual(error.exception.kind, "generation-running")
        with self.assertRaises(Rejected) as conflict:
            self.db.accept(USER, args | {"timezone": "UTC"})
        self.assertEqual(conflict.exception.kind, "request-conflict")
        self.assertTrue(self.db.commit(job, [item("自动摘录")]))
        now = self.db.get(USER, DAY)["report"]
        self.assertEqual((now["id"], now["created_at"]), (old["id"], old["created_at"]))
        self.assertNotEqual(now["revision"], old["revision"])
        self.assertNotEqual(now["items"][0]["id"], old["items"][0]["id"])
        self.assertFalse(self.db.commit(job, [item("迟到")]))
        self.assertEqual(self.db.accept(USER, args), (receipt, None))
        with self.assertRaises(Rejected) as stale:
            self.db.accept(USER, request(old))
        self.assertEqual(stale.exception.kind, "revision-conflict")
        self.assertIsNone(self.db.get("other", DAY)["report"])

    def test_concurrent_manual_edit_invalidates_job_not_next_attempt(self) -> None:
        old = self.manual()
        _, first = self.db.accept(USER, request(old))
        assert first
        edited = self.manual(old)
        receipt, second = self.db.accept(USER, request(edited))
        assert second
        self.assertFalse(self.db.commit(first, [item("过期正文")]))
        self.db.fail(first, "interrupted")
        self.assertEqual(
            self.db.get(USER, DAY), {"report": edited, "generation": receipt}
        )
        self.db.fail(second, "no-records")
        self.assertEqual(
            self.db.get(USER, DAY),
            {
                "report": edited,
                "generation": {"status": "failed", "reason": "no-records"},
            },
        )

    def test_absent_create_delete_cannot_revive_or_overwrite_new_job(self) -> None:
        _, first = self.db.accept(USER, request())
        assert first
        created = self.manual()
        args = request(created)
        args.pop("timezone")
        self.db.save(USER, "delete", args, signature("delete", args), [])
        receipt, second = self.db.accept(USER, request())
        assert second
        self.assertFalse(self.db.commit(first, [item("迟到结果")]))
        self.assertEqual(
            self.db.get(USER, DAY), {"report": None, "generation": receipt}
        )
        self.assertTrue(self.db.commit(second, [item("第二次")]))
        self.assertNotEqual(self.db.get(USER, DAY)["report"]["id"], created["id"])

    def test_interrupted_acceptance_is_not_replayed(self) -> None:
        old = self.manual()
        args = request(old)
        receipt, _ = self.db.accept(USER, args)
        self.db.db.close()
        self.db = Reports(self.path, PAGE)
        self.addCleanup(self.db.db.close)
        self.assertEqual(
            self.db.get(USER, DAY),
            {
                "report": old,
                "generation": {"status": "failed", "reason": "interrupted"},
            },
        )
        self.assertEqual(self.db.accept(USER, args), (receipt, None))
        _, job = self.db.accept(USER, request(old))
        self.assertIsNotNone(job)

    def test_invalid_output_rolls_back_and_old_receipts_survive_upgrade(self) -> None:
        old = self.manual()
        _, job = self.db.accept(USER, request(old))
        assert job
        duplicate = item("duplicate")
        with self.assertRaises(Rejected):
            self.db.commit(job, [duplicate, duplicate])
        self.assertTrue(self.db.current(job))
        self.assertEqual(self.db.load(USER, DAY), old)
        self.db.fail(job, "generation-failed")
        timed = request(old)
        saved, _ = self.db.accept(USER, timed)
        key = timed["request_id"]
        self.assertEqual(self.db.repeat(USER, key, signature("generate", timed)), saved)
        with patch(
            "modules.daily_report.dated_documents.time.time",
            return_value=time.time() + 86402,
        ):
            self.assertIsNone(self.db.repeat(USER, key, signature("generate", timed)))
        legacy = Documents(self.path.parent / "legacy.sqlite3", PAGE)
        args = request()
        saved = legacy.save(
            USER, "generate", args, signature("generate", args), [item("旧版已有正文")]
        )
        legacy.db.close()
        current = Reports(self.path.parent / "legacy.sqlite3", PAGE)
        self.addCleanup(current.db.close)
        self.assertEqual(current.accept(USER, args), (saved, None))
        self.assertEqual(current.load(USER, DAY), saved)


class SelectionTest(TestCase):
    def test_static_demo_escapes_markup(self) -> None:
        html = render(
            {
                "date": DAY,
                "items": [{"title": "09:00 · <script>", "content": "<img src=x>"}],
            },
            1,
            3,
        )
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)

    def test_daylight_saving_and_skipped_day(self) -> None:
        for stamp, hours in (("2026-03-08", 23), ("2026-11-01", 25)):
            a, b = window(date.fromisoformat(stamp), ZoneInfo("America/New_York"))
            self.assertEqual(
                (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(),
                hours * 3600,
            )
        with self.assertRaises(ValueError):
            window(date(2011, 12, 30), ZoneInfo("Pacific/Apia"))

    def test_groups_sources_and_quotes_untrusted_text(self) -> None:
        def row(source: str, kind: str, text: str, evidence: str = "observed") -> Frame:
            return {
                "id": str(uuid7()),
                "started_at": "2026-12-21T01:02:00Z",
                "type": kind,
                "content": text,
                "raw_data_id": source,
                "evidence": evidence,
            }

        rows = [
            row("a", "base", "已采集"),
            row("a", "message", "问题"),
            row("a", "message", "回答"),
            row("b", "message", "问题"),
            row("c", "summary", "[链接](https://example.invalid)", "inferred"),
        ]
        generated = select_items(rows, ZoneInfo("Asia/Shanghai"))
        self.assertEqual(len(generated), 2)
        body = "\n".join(r["content"] for r in generated)
        self.assertNotIn("已采集", body)
        self.assertIn("问题\n\n回答", body)
        self.assertIn("推断：", body)
        self.assertNotIn("[链接](", body)
        self.assertTrue(all(set(r) == {"id", "title", "content"} for r in generated))
        self.assertEqual(select_items([], ZoneInfo("UTC")), [])


class PermitTest(UploadCase):
    def test_single_registration_scope_runtime_and_final_admission(self) -> None:
        target = self.base / "app"
        stage(REPORT, target)
        key, rev = publish(self.db, target)
        path = f"/api/dev0-1/modules/{key}"
        before = self.client.get(path, headers=self.headers).json()
        self.client.put(
            path + "/access",
            headers=self.headers,
            json={
                "base_policy_revision": before["policy_revision"],
                "enabled": True,
                "granted_permissions": ["records.read"],
            },
        ).raise_for_status()
        entry = lookup(self.db, 1, key)
        call = AppCall.model_validate(
            {
                "app_id": entry.definition.id,
                "installation_id": str(key),
                "app_revision": str(rev),
                "service": "ear.reports",
                "version": "1.0",
                "method": "generate",
                "arguments": request(),
            }
        )
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT token_hash FROM sessions WHERE user_id=1"
            ).fetchone()
            assert row
            token = row["token_hash"]

        async def scenario() -> None:
            link = Link(
                asyncio.StreamReader(), "demo.processor", "demo.conversation.main"
            )
            link.refresh(
                {
                    "service": call.service,
                    "revision": 1,
                    "bindings": [
                        {"id": "b", "provider": call.app_id, "version": "1.0"}
                    ],
                }
            )
            gateway = Gateway(self.db, link)
            ctx = Context(
                1,
                token,
                call,
                entry.policy_revision,
                "b",
                Needs(permissions=["records.read"]),
                time.monotonic() + 10,
                "runtime",
            )
            gateway.contexts["interactive"] = ctx

            def rpc(method: str, args: Frame, instance: str = "runtime") -> Frame:
                return {
                    "caller": {"module": call.app_id, "instance": instance},
                    "service": "ear.context",
                    "version": "1.0",
                    "method": method,
                    "arguments": args,
                }

            task = str(uuid7())
            a, b = window(date.fromisoformat(DAY), ZoneInfo("Asia/Shanghai"))
            start: Frame = {
                "user_context": "interactive",
                "task_id": task,
                "start": a,
                "end": b,
            }
            with self.assertRaises(Rejected):
                await gateway.resolve(
                    rpc("begin_task", start | {"start": "2026-12-21T00:00:00Z"})
                )
            permit = (await gateway.resolve(rpc("begin_task", start)))["task_context"]
            with self.assertRaises(Rejected):
                await gateway.resolve(rpc("begin_task", start))
            gateway.contexts.clear()
            auth = {"user_context": permit, "task_id": task}
            query = {"start": a, "end": b}
            for fields in ({"start": b}, {"user_id": 2}, {"time_match": "ends_in"}):
                with self.assertRaises(Rejected):
                    await gateway.resolve(
                        rpc("read_records", auth | {"filter": query | fields})
                    )
            with self.assertRaises(Rejected):
                await gateway.resolve(rpc("end_task", auth, "other"))
            with self.assertRaises(Rejected):
                await gateway.resolve(rpc("end_task", auth | {"task_id": str(uuid7())}))
            self.assertEqual(
                (await gateway.resolve(rpc("read_records", auth | {"filter": query})))[
                    "items"
                ],
                [],
            )
            self.assertEqual(
                await gateway.resolve(rpc("end_task", auth)), {"accepted": True}
            )
            with self.assertRaises(Rejected):
                await gateway.resolve(rpc("end_task", auth))

        asyncio.run(scenario())
