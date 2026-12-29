"""批量补处理、失败重试与重处理；只使用隔离 PostgreSQL 和合成原件。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid7

from fastapi.testclient import TestClient

from src.eupho_core.common import API_PREFIX
from src.eupho_core.http.errors import FORBIDDEN, ApiError
from src.eupho_core.modules.models import Object
from src.eupho_core.processing.batch import (
    BatchSubmitRequest,
    ReviewedSubmitRequest,
    submit_batch,
)
from src.eupho_core.processing.capabilities import DescribedProcessor
from src.eupho_core.processing.live_tasks import LiveRun, schedule
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.raw_data.storage import save
from src.eupho_core.server import create_app
from tests.support import DatabaseTest
from tests.test_auth import admin_headers
from tests.test_live_tasks import NAME, OTHER, process, raw
from tests.test_raw_api import SAMPLE

BATCH = f"{API_PREFIX}/processing/batch"
PREVIEW = BATCH + "/preview"


class BatchProcessingTest(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.online: dict[str, tuple[DescribedProcessor, LiveRun]] = {}
        self.bind(NAME)
        runtime = Mock(spec=ProcessorRuntime)
        runtime.snapshot = self.snapshot
        runtime.lookup = self.online.get
        self.service = create_app(self.db, runtime=runtime, legacy_data_api=True)
        self.client = self.enterContext(TestClient(self.service))
        self.headers = admin_headers(self.db, self.client)
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('beta','b','fixture')"
            )
            for name in (NAME, OTHER):
                conn.execute(
                    """INSERT INTO processor_access(user_id,processor,enabled,policy_revision,approved_inputs)
                    VALUES (1,%s,true,%s,ARRAY['imu|-|text/csv','gps|*|*'])""",
                    (name, uuid7()),
                )

    def snapshot(self) -> dict[str, DescribedProcessor]:
        asyncio.get_running_loop()
        return {name: entry for name, (entry, _) in self.online.items()}

    def bind(self, name: str) -> None:
        entry = process(name)
        run = LiveRun.start(entry, lambda: self.online.get(name) == (entry, run))
        self.online[name] = entry, run

    def upload(self, user: int = 1, **changes: object) -> str:
        data = raw(**changes)
        save(self.db, user, data, BytesIO(SAMPLE), on_create=schedule([]))
        return str(data.id)

    def preview(self, **body: object) -> Object:
        return (
            self.client.post(PREVIEW, headers=self.headers, json=body)
            .raise_for_status()
            .json()
        )

    def manifest(self, **body: object) -> Object:
        preview = self.preview(**body)
        del preview["has_more"]
        return preview

    def submit(self, body: Object) -> list[Object]:
        return (
            self.client.post(BATCH, headers=self.headers, json=body)
            .raise_for_status()
            .json()["items"]
        )

    def failed(self) -> tuple[str, str]:
        raw_id = self.upload()
        (result,) = self.submit(self.manifest(processor=NAME))
        task_id = result["processing_id"]
        self.fail_queued()
        return raw_id, task_id

    def fail_queued(self) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE processing_tasks SET status='failed', failure='interrupted',
                   attempts=attempts+1,updated_at=clock_timestamp() WHERE status='queued'"""
            )

    def confirmed(self, preview: Object) -> Object:
        return {
            "items": preview["items"],
            "preview_token": preview["preview_token"],
            "mode": preview["mode"],
            "confirmed": True,
            "confirmed_count": preview["count"],
        }

    def counts(self, count: int) -> None:
        with self.db.connect() as conn:
            row = conn.execute("""SELECT (SELECT count(*) FROM processing_tasks WHERE user_id=1) AS tasks,
                (SELECT count(*) FROM processing_requests WHERE user_id=1) AS receipts""").fetchone()
        self.assertEqual(row, {"tasks": count, "receipts": count})

    def test_filtered_preview_is_read_only_and_fixed(self) -> None:
        self.bind("lab.unapproved.main")
        start = "2026-12-17T10:00:01Z"
        end = "2026-12-17T10:00:02Z"
        self.upload()  # 终点恰为查询起点
        self.upload(started_at=end, ended_at=None)
        self.upload(user=2, ended_at=end)
        self.upload(type="gps", ended_at=end)
        self.upload(format="lab.imu.v1", ended_at=end)
        self.upload(media_type=None, ended_at=end)
        span = self.upload(ended_at=end)
        point = self.upload(started_at=start, ended_at=None)
        self.assertEqual(self.preview(processor=OTHER)["items"], [])
        body = self.manifest(start=start, end=end)
        self.assertEqual(
            [(i["raw_data_id"], i["processor"]) for i in body["items"]],
            [(point, NAME), (span, NAME)],
        )
        self.counts(0)
        self.bind(OTHER)
        newest = self.upload(started_at=start, ended_at=None)
        self.assertEqual(len(self.preview(start=start, end=end)["items"]), 6)
        results = self.submit(body)
        self.assertEqual(
            [r["request_id"] for r in results], [i["request_id"] for i in body["items"]]
        )
        self.assertTrue(all(r["processing_id"] and r["error"] is None for r in results))
        self.assertEqual(self.submit(body), results)
        remaining = self.preview(start=start, end=end, processor=NAME)
        self.assertEqual([i["raw_data_id"] for i in remaining["items"]], [newest])
        self.assertFalse(remaining["has_more"])
        self.counts(2)

    def test_bounded_submission_and_no_automatic_next_batch(self) -> None:
        ids = [self.upload() for _ in range(101)]
        page = self.preview()
        self.assertTrue(page.pop("has_more"))
        items = page["items"]
        self.assertEqual(len({i["request_id"] for i in items}), 100)
        self.assertEqual([i["raw_data_id"] for i in items], ids[:0:-1])
        for invalid in (
            [],
            items + items[:1],
            [items[0] | {"retry_processing_id": None}],
        ):
            response = self.client.post(
                BATCH, headers=self.headers, json=page | {"items": invalid}
            )
            self.assertEqual(response.status_code, 422)
        self.assertEqual(len(self.submit(page)), 100)
        self.counts(100)
        self.assertEqual([i["raw_data_id"] for i in self.preview()["items"]], ids[:1])
        self.fail_queued()
        explicit = self.preview(mode="reprocess", processor=NAME, raw_data_ids=ids[1:])
        self.assertEqual(explicit["count"], 100)
        self.assertEqual(len(self.submit(self.confirmed(explicit))), 100)
        self.counts(200)

    def test_confirmed_list_is_bound_to_owner_and_order(self) -> None:
        shared = self.upload()
        self.upload()
        # 另一账号对同 ID 的原件已有任务，不能影响本人的预览或取得本人的清单。
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO processor_access(user_id,processor,enabled,policy_revision,approved_inputs)
                VALUES (2,%s,true,%s,ARRAY['imu|*|*'])""",
                (NAME, uuid7()),
            )
        save(
            self.db,
            2,
            raw(id=shared),
            BytesIO(SAMPLE),
            on_create=schedule([self.online[NAME][1]]),
        )
        body = self.manifest()
        first, second = body["items"]
        for changed in (
            [second],
            [second, first],
            [first, first],
            [first | {"request_id": str(uuid7())}, second],
        ):
            response = self.client.post(
                BATCH, headers=self.headers, json=body | {"items": changed}
            )
            self.assertEqual(response.status_code, 409)
        with self.assertRaises(ApiError) as caught:
            asyncio.run(
                submit_batch(
                    self.db, 2, self.online.get, BatchSubmitRequest.model_validate(body)
                )
            )
        self.assertEqual(caught.exception.definition.name, "processing-conflict")
        self.counts(0)

    def test_business_conflicts_are_local_and_never_retry_history(self) -> None:
        self.bind(OTHER)
        self.upload()
        before = self.manifest()
        duplicate = self.manifest(processor=NAME)
        accepted = self.submit(duplicate)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET status='failed',failure='interrupted'"
            )
        self.assertEqual(self.submit(duplicate), accepted)
        results = self.submit(before)
        by_name = {
            i["processor"]: r for i, r in zip(before["items"], results, strict=True)
        }
        self.assertEqual(by_name[NAME]["error"], "processing-conflict")
        self.assertIsNone(by_name[NAME]["processing_id"])
        self.assertIsNotNone(by_name[OTHER]["processing_id"])
        self.counts(2)

    def test_all_statuses_and_versions_exclude_preview_and_submission(self) -> None:
        statuses = [
            "queued",
            "running",
            "succeeded",
            "partial",
            "failed",
            "cancelled",
            "rejected",
        ]
        ids = [self.upload() for _ in statuses]
        before = self.manifest()
        self.submit(self.manifest())
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE processing_tasks t SET processor_version='old',status=s,attempts=1,
                claim_id=CASE WHEN s='running' THEN %s END,
                lease_until=CASE WHEN s='running' THEN now()+interval '1 minute' END,
                result_count=CASE WHEN s IN ('partial','succeeded') THEN 0 END,
                failure=CASE WHEN s='failed' THEN 'interrupted' END,
                rejection_reason=CASE WHEN s='rejected' THEN 'unsupported' END,
                rejection_message=CASE WHEN s='rejected' THEN '不支持' END,
                coverage=CASE WHEN s='partial' THEN
                    '{"succeeded_units":1,"failed_units":1,"gaps":[],"gaps_truncated":false}'::jsonb END
                FROM unnest(%s::uuid[],%s::text[]) AS v(raw_id,s) WHERE t.raw_data_id=v.raw_id""",
                (uuid7(), ids, statuses),
            )
        self.assertEqual(self.preview()["items"], [])
        self.assertEqual(
            [r["error"] for r in self.submit(before)],
            ["processing-conflict"] * len(ids),
        )
        self.counts(len(ids))
        explicit = self.preview(mode="reprocess", processor=NAME, raw_data_ids=ids)
        self.assertEqual(explicit["skipped_ids"], ids[:2])
        self.assertEqual([i["raw_data_id"] for i in explicit["items"]], ids[2:])
        self.assertTrue(
            all(i["processing_id"] for i in self.submit(self.confirmed(explicit)))
        )

    def test_rechecks_binding_and_policy_after_preview(self) -> None:
        self.bind(OTHER)
        self.upload()
        body = self.manifest()
        self.bind(NAME)
        del self.online[OTHER]
        self.assertCountEqual(
            [r["error"] for r in self.submit(body)],
            ["processor-policy-conflict", "service-unavailable"],
        )
        body = self.manifest()
        with self.db.connect() as conn:
            conn.execute("UPDATE processor_access SET enabled=false")
        self.assertEqual(self.submit(body)[0]["error"], "processor-disabled")
        self.assertEqual(self.preview()["items"], [])
        self.counts(0)

    def test_caller_revocation_stops_before_next_item(self) -> None:
        self.upload()
        self.upload()
        body = self.manifest()
        calls = 0

        async def recheck() -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ApiError(FORBIDDEN)

        with self.assertRaises(ApiError) as caught:
            asyncio.run(
                submit_batch(
                    self.db,
                    1,
                    self.online.get,
                    BatchSubmitRequest.model_validate(body),
                    recheck=recheck,
                )
            )
        self.assertEqual(caught.exception.definition, FORBIDDEN)
        self.counts(1)
        self.submit(body)
        self.counts(2)

    def test_competing_previews_and_idempotent_resends(self) -> None:
        self.upload()
        one, two = self.manifest(), self.manifest()
        barrier = Barrier(4)

        def race(body: Object) -> Object:
            barrier.wait(timeout=10)
            return self.submit(body)[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            a, b, c, d = pool.map(race, [one, two, one, two])
        self.assertEqual((a, b), (c, d))
        self.assertCountEqual([a["error"], b["error"]], [None, "processing-conflict"])
        self.counts(1)

    def test_explicit_targets_and_ineligible_history(self) -> None:
        raw_id, task_id = self.failed()
        other, old = self.failed()
        missing = str(uuid7())
        untouched = self.upload()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET processor_version='old' WHERE id=%s",
                (old,),
            )
        retry = self.preview(
            mode="retry", processor=NAME, processing_ids=[missing, task_id, old]
        )
        self.assertEqual(retry["skipped_ids"], [missing, old])
        self.assertEqual(retry["count"], 1)
        self.assertFalse(retry["has_more"])
        self.assertEqual(retry["items"][0]["processing_id"], task_id)
        self.assertEqual(
            self.preview(mode="retry", processor=OTHER, processing_ids=[task_id])[
                "items"
            ],
            [],
        )
        fresh = self.preview(
            mode="reprocess",
            processor=NAME,
            raw_data_ids=[raw_id, untouched, other, missing],
        )
        self.assertEqual(fresh["skipped_ids"], [untouched, missing])
        self.assertEqual(
            [item["processing_id"] for item in fresh["items"]], [task_id, old]
        )
        self.counts(2)
        body = self.confirmed(retry)
        receipt = self.submit(body)
        self.assertEqual(receipt[0]["processing_id"], task_id)
        self.assertEqual(self.submit(body), receipt)
        # 在途不预览；另一项即使旧版本也可以独立新建，不覆盖原批次。
        self.assertEqual(
            self.preview(mode="reprocess", processor=NAME, raw_data_ids=[raw_id])[
                "items"
            ],
            [],
        )
        conflict, accepted = self.submit(self.confirmed(fresh))
        self.assertEqual(conflict["error"], "processing-conflict")
        self.assertNotIn(accepted["processing_id"], (old, None))
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT status,attempts,failure FROM processing_tasks WHERE id=%s",
                    (task_id,),
                ).fetchone(),
                {"status": "queued", "attempts": 1, "failure": None},
            )
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM processing_tasks WHERE id=%s", (old,)
                ).fetchone(),
                {"status": "failed"},
            )
        # 即使重新失败，同一回执不重排，早先未受理的另一模式也不能再生效。
        self.fail_queued()
        self.assertEqual(self.submit(body), receipt)
        self.assertEqual(self.submit(self.confirmed(fresh)), [conflict, accepted])

    def test_modes_are_disjoint_and_require_exact_confirmation(self) -> None:
        raw_id = self.upload()
        legacy = self.manifest()
        task_id = self.submit(legacy)[0]["processing_id"]
        self.fail_queued()
        request: Object = {
            "mode": "retry",
            "processor": NAME,
            "processing_ids": [task_id],
        }
        for changed in (
            {"mode": "reprocess"},
            {"mode": None},
            {"processor": None},
            {"limit": 1},
            {"start": None},
            {"raw_data_ids": [raw_id]},
            {"processing_ids": list[str]()},
            {"processing_ids": [task_id, task_id]},
            {"processing_ids": [str(uuid7()) for _ in range(101)]},
        ):
            self.assertEqual(
                self.client.post(
                    PREVIEW, headers=self.headers, json=request | changed
                ).status_code,
                422,
            )
        retry = self.confirmed(self.preview(**request))
        for changed in (
            {"confirmed": False},
            {"confirmed": 1},
            {"confirmed_count": True},
            {"confirmed_count": 2},
            {"confirmed_count": "1"},
            {"items": legacy["items"]},
        ):
            self.assertEqual(
                self.client.post(
                    BATCH, headers=self.headers, json=retry | changed
                ).status_code,
                422,
            )
        for key in ("confirmed", "confirmed_count", "mode"):
            partial = retry.copy()
            del partial[key]
            self.assertEqual(
                self.client.post(BATCH, headers=self.headers, json=partial).status_code,
                422,
            )
        item = retry["items"][0]
        for forged in (
            retry | {"mode": "reprocess"},
            retry | {"preview_token": legacy["preview_token"]},
            legacy | {"preview_token": retry["preview_token"]},
            retry | {"items": [item | {"processing_id": str(uuid7())}]},
            retry | {"items": [item | {"history_revision": "0" * 64}]},
        ):
            self.assertEqual(
                self.client.post(BATCH, headers=self.headers, json=forged).status_code,
                409,
            )
        self.counts(1)

    def test_racing_retry_and_reprocess_bind_history_even_after_completion(
        self,
    ) -> None:
        raw_id, task_id = self.failed()
        first = self.confirmed(
            self.preview(mode="retry", processor=NAME, processing_ids=[task_id])
        )
        second = self.confirmed(
            self.preview(mode="reprocess", processor=NAME, raw_data_ids=[raw_id])
        )
        barrier = Barrier(4)

        def race(body: Object) -> Object:
            barrier.wait(timeout=10)
            return self.submit(body)[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            a, b, c, d = pool.map(race, [first, second, first, second])
        self.assertEqual((a, b), (c, d))
        self.assertCountEqual([a["error"], b["error"]], [None, "processing-conflict"])
        self.fail_queued()
        self.assertEqual(self.submit(first), [a])
        self.assertEqual(self.submit(second), [b])
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) AS n FROM processing_requests"
                ).fetchone(),
                {"n": 2},
            )

    def test_single_entry_invalidates_review_but_shares_receipts(self) -> None:
        raw_id, task_id = self.failed()
        request: Object = {
            "mode": "retry",
            "processor": NAME,
            "processing_ids": [task_id],
        }
        retry = self.confirmed(self.preview(**request))
        stale = self.confirmed(self.preview(**request))
        fresh = self.confirmed(
            self.preview(mode="reprocess", processor=NAME, raw_data_ids=[raw_id])
        )
        item = retry["items"][0]
        single = {
            k: item[k]
            for k in ("raw_data_id", "processor", "request_id", "policy_revision")
        }
        path = API_PREFIX + "/processing"
        self.client.post(
            path, headers=self.headers, json=single | {"retry_processing_id": task_id}
        ).raise_for_status()
        self.fail_queued()
        self.assertEqual(self.submit(retry)[0]["processing_id"], task_id)
        self.assertEqual(self.submit(stale)[0]["error"], "processing-conflict")
        self.assertEqual(self.submit(fresh)[0]["error"], "processing-conflict")
        self.assertEqual(
            self.client.post(
                path, headers=self.headers, json=single | {"retry_processing_id": None}
            ).status_code,
            409,
        )
        new = self.confirmed(
            self.preview(mode="reprocess", processor=NAME, raw_data_ids=[raw_id])
        )
        self.assertNotIn(self.submit(new)[0]["processing_id"], (None, task_id))
        self.fail_queued()
        self.assertEqual(self.preview(**request)["skipped_ids"], [task_id])
        # 单项可指定较旧的失败批次；它被重试后，最新批次 ID 虽不变，原件历史已变。
        pending = self.confirmed(
            self.preview(mode="reprocess", processor=NAME, raw_data_ids=[raw_id])
        )
        self.client.post(
            path,
            headers=self.headers,
            json=single | {"request_id": str(uuid7()), "retry_processing_id": task_id},
        ).raise_for_status()
        self.fail_queued()
        self.assertEqual(self.submit(pending)[0]["error"], "processing-conflict")

    def test_reviewed_items_recheck_caller_policy_and_binding(self) -> None:
        _, first = self.failed()
        _, second = self.failed()
        request: Object = {
            "mode": "retry",
            "processor": NAME,
            "processing_ids": [first, second],
        }
        body = self.confirmed(self.preview(**request))
        calls = 0

        async def recheck() -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ApiError(FORBIDDEN)

        with self.assertRaises(ApiError) as caught:
            asyncio.run(
                submit_batch(
                    self.db,
                    1,
                    self.online.get,
                    ReviewedSubmitRequest.model_validate(body),
                    recheck=recheck,
                )
            )
        self.assertEqual(caught.exception.definition, FORBIDDEN)
        remaining = self.preview(**request)
        self.assertEqual([i["processing_id"] for i in remaining["items"]], [second])
        self.bind(NAME)
        self.assertEqual(
            [i["error"] for i in self.submit(body)], ["processor-policy-conflict"] * 2
        )
        new = self.confirmed(self.preview(**request))
        with self.db.connect() as conn:
            conn.execute("UPDATE processor_access SET policy_revision=%s", (uuid7(),))
        self.assertEqual(self.submit(new)[0]["error"], "processor-policy-conflict")
        self.assertEqual(self.preview(**request)["items"], [])
        with self.db.connect() as conn:
            conn.execute("UPDATE processor_access SET enabled=false")
        self.assertEqual(self.submit(new)[0]["error"], "processor-disabled")

    def test_http_contract_and_limits(self) -> None:
        paths = self.service.openapi()["paths"]
        for path, limit in ((PREVIEW, 16), (BATCH, 64)):
            self.assertEqual(set(paths[path]), {"post"})
            self.assertNotIn(path.replace("dev0-3", "dev0-2"), paths)
            self.assertEqual(self.client.post(path, json={}).status_code, 401)
            self.assertEqual(
                self.client.post(path, content=b"x" * (limit * 1024 + 1)).status_code,
                413,
            )
        for body in (
            {"limit": 0},
            {"limit": 101},
            {"limit": True},
            {"user_id": 1},
            {"start": "2026-01-01"},
            {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:00Z"},
        ):
            self.assertEqual(
                self.client.post(PREVIEW, headers=self.headers, json=body).status_code,
                422,
            )
