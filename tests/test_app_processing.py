"""通过模拟的 Tenon 调用串联真实 App 授权、HTTP、任务提交和隔离数据库。"""

import asyncio
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid7

from fastapi.testclient import TestClient

from src.eupho_core.common import API_PREFIX
from src.eupho_core.gateway import context
from src.eupho_core.modules.models import AppCall, Object
from src.eupho_core.processing import batch
from src.eupho_core.processing.consents import admit_processor
from src.eupho_core.processing.live_tasks import LiveRun
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.server import create_app
from src.tenon_rpc import Rejected
from tests.test_apps import GRANTS, MODULES, AppCase, request, rpc, sample
from tests.test_auth import admin_headers
from tests.test_live_tasks import NAME, process

TASKS = API_PREFIX + "/processing"
RAW = "raw_data.read_metadata"
READ = "processing.read"
WRITE = "processing.submit"
ALL = [RAW, READ, WRITE, "records.read"]


class AppProcessingCase(AppCase):
    def setUp(self) -> None:
        super().setUp()
        desc = sample()
        desc["requested_permissions"] = ALL
        desc["exports"].update(
            {
                "metadata": {"permissions": [RAW]},
                "history": {"permissions": [READ]},
                "submit": {"permissions": [WRITE]},
                "preview": {"permissions": [READ, RAW]},
                "batch": {"permissions": [READ, RAW, WRITE]},
            }
        )
        self.connect(None)
        self.connect(desc)
        self.app = self.change(self.entry(), True, ALL)
        self.put(self.data).raise_for_status()
        candidate = process()
        admit_processor(self.db, candidate, lambda: True)
        self.run_task = LiveRun.start(candidate, lambda: True)
        runtime = MagicMock(spec=ProcessorRuntime)
        runtime.snapshot.return_value = {NAME: candidate}
        runtime.lookup.side_effect = {NAME: (candidate, self.run_task)}.get
        self.http = self.enterContext(
            TestClient(create_app(self.db, self.gateway, runtime))
        )
        self.raw_id = self.data["id"]

    def call(
        self, export: str, operation: str, *, version: str = "3.1", **params: object
    ) -> Object:
        async def invoke(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            payload = {"user_context": args["user_context"], **params}
            try:
                result = await self.gateway.callback(
                    rpc(operation, payload) | {"version": version}
                )
            except Rejected as exc:
                result = {"rejected": exc.kind}
            return {"status": 200, "body": result}

        call = AppCall.model_validate(
            request(self.app) | {"method": export, "arguments": {}}
        )
        self.transport.side_effect = invoke
        try:
            status, result = self.portal.call(
                self.gateway.forward, 1, self.token(), call
            )
        finally:
            self.transport.side_effect = None
        self.assertEqual(status, 200)
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)
        return result

    def approve(self) -> str:
        entries = (
            self.http.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        proc = next(m for m in entries if m["id"] == NAME)
        revision = (
            self.http.put(
                f"{GRANTS}/{NAME}",
                headers=self.headers,
                json={
                    "base_policy_revision": proc["policy_revision"],
                    "confirm_inputs": True,
                },
            )
            .raise_for_status()
            .json()["policy_revision"]
        )
        self.assertIsInstance(revision, str)
        return str(revision)


class AppProcessingTest(AppProcessingCase):
    def test_only_current_export_permissions_and_version_allow_access(self) -> None:
        # 账号已给应用全部权限，但每个业务方法只能使用自己声明的权限。
        for export, op in (
            ("scan", "read_processing"),
            ("scan", "read_raw_data"),
            ("metadata", "read_processors"),
            ("history", "get_raw_data"),
            ("history", "submit_processing"),
            ("history", "preview_processing_batch"),
            ("preview", "submit_processing_batch"),
            ("submit", "get_processing"),
            ("batch", "read_records"),
            ("batch", "get_raw_file"),
        ):
            with self.subTest(export=export, operation=op):
                self.assertEqual(
                    self.call(export, op), {"rejected": "permission-denied"}
                )
        self.assertEqual(
            self.call("metadata", "read_raw_data", filter={}, version="3.0"),
            {"rejected": "permission-denied"},
        )
        invalid: list[Object] = [
            {"filter": {"user_id": 2}},
            {"filter": {}, "user_id": 2},
            {"filter": {"limit": 101}},
        ]
        for options in invalid:
            self.assertEqual(
                self.call("history", "read_processing", **options),
                {"rejected": "invalid-input"},
            )
        self.assertEqual(
            self.call("metadata", "get_raw_data", raw_data_id="bad"),
            {"rejected": "invalid-input"},
        )
        self.assertEqual(
            self.call("history", "get_processing", processing_id=str(uuid7())),
            {"rejected": "not-found"},
        )
        self.assertEqual(
            self.call("scan", "read_records", filter={})["items"][0]["type"], "base"
        )

    def test_raw_metadata_projection_account_and_byte_limited_paging(self) -> None:
        other_id = str(uuid7())
        self.put(
            self.data | {"id": other_id}, headers=admin_headers(self.db, self.client)
        ).raise_for_status()
        cases: list[tuple[str, str, Object]] = [
            ("metadata", "get_raw_data", {"raw_data_id": other_id}),
            ("history", "read_processing", {"filter": {"raw_data_id": other_id}}),
        ]
        for export, operation, params in cases:
            self.assertEqual(
                self.call(export, operation, **params), {"rejected": "not-found"}
            )
        current = (
            self.client.get(self.path, headers=self.headers).raise_for_status().json()
        )
        del current["user_id"]
        self.assertEqual(
            self.call("metadata", "get_raw_data", raw_data_id=self.raw_id), current
        )
        later = str(uuid7())
        self.put(self.data | {"id": later}).raise_for_status()
        with patch.object(context, "PAGE_BYTES", 1000):
            first = self.call("metadata", "read_raw_data", filter={"type": ["imu"]})
            self.assertEqual([r["id"] for r in first["items"]], [later])
            self.assertIsNotNone(first["next_cursor"])
            self.assertEqual(
                self.call(
                    "metadata", "read_raw_data", filter={"cursor": first["next_cursor"]}
                ),
                {"rejected": "invalid-cursor"},
            )
            self.assertEqual(
                self.call(
                    "metadata",
                    "read_raw_data",
                    filter={"cursor": first["next_cursor"], "type": ["imu"]},
                ),
                {"items": [current], "next_cursor": None},
            )

    def test_processor_policy_single_submit_retry_and_cross_entry_replay(self) -> None:
        body = {
            "raw_data_id": self.raw_id,
            "processor": NAME,
            "policy_revision": "a" * 64,
            "request_id": str(uuid7()),
            "retry_processing_id": None,
        }
        self.assertEqual(
            self.call("submit", "submit_processing", request=body),
            {"rejected": "processor-disabled"},
        )
        revision = self.approve()
        self.assertEqual(
            self.call("submit", "submit_processing", request=body),
            {"rejected": "processor-policy-conflict"},
        )
        body["policy_revision"] = revision
        started = self.call("submit", "submit_processing", request=body)
        self.assertEqual(started["status"], "queued")
        self.assertEqual(
            self.http.post(TASKS, headers=self.headers, json=body)
            .raise_for_status()
            .json(),
            started,
        )
        self.assertEqual(
            self.call(
                "history",
                "read_processing",
                filter={"status": ["queued"], "processor": NAME},
            ),
            {"items": [started], "next_cursor": None},
        )
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET status='failed',failure='interrupted' WHERE id=%s",
                (started["id"],),
            )
        retry = body | {
            "retry_processing_id": started["id"],
            "request_id": str(uuid7()),
        }
        retried = self.call("submit", "submit_processing", request=retry)
        self.assertEqual((retried["id"], retried["status"]), (started["id"], "queued"))
        self.assertEqual(
            self.call("history", "get_processing", processing_id=started["id"]), retried
        )
        self.assertEqual(
            self.call("preview", "preview_processing_batch", request={})["items"], []
        )

    def test_revoke_stops_remaining_items_and_receipts_survive(self) -> None:
        self.put(self.data | {"id": str(uuid7())}).raise_for_status()
        self.approve()
        preview = self.call(
            "preview", "preview_processing_batch", request={"processor": NAME}
        )
        self.assertEqual(len(preview["items"]), 2)
        submission = {k: preview[k] for k in ("items", "preview_token")}
        submit = batch.submit_processing

        async def revoke_after_first(*args: Any, **kwargs: Any) -> object:
            task = await submit(*args, **kwargs)
            await asyncio.to_thread(self.change, self.app, True, [READ])
            return task

        with patch.object(
            batch, "submit_processing", side_effect=revoke_after_first
        ) as wrapped:
            self.assertEqual(
                self.call("batch", "submit_processing_batch", request=submission),
                {"rejected": "permission-denied"},
            )
            self.assertEqual(wrapped.call_count, 1)
        self.assertEqual(
            len(self.http.get(TASKS, headers=self.headers).json()["items"]), 1
        )
        receipt = (
            self.http.post(TASKS + "/batch", headers=self.headers, json=submission)
            .raise_for_status()
            .json()
        )
        self.app = self.change(self.entry(), True, ALL)
        self.assertEqual(
            self.call("batch", "submit_processing_batch", request=submission), receipt
        )
        self.assertEqual(
            len(self.http.get(TASKS, headers=self.headers).json()["items"]), 2
        )
