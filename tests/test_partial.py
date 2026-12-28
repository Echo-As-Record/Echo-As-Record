"""部分成功不放宽回执、暂存或授权要求；缺口仅属于本人批次历史。"""

from datetime import timedelta
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid7

from fastapi.testclient import TestClient

from src.eupho_core.common import API_PREFIX
from src.eupho_core.processing.coverage import MAX_GAPS, Coverage
from src.eupho_core.processing.outcomes import history
from src.eupho_core.raw_data.models import RawData
from src.eupho_core.server import create_app
from src.tenon_rpc import Frame
from tests.candidates import complete
from tests.live_support import NAME, LiveCase, metadata
from tests.test_task_context import ROW

GAP: Frame = {"start_ms": 20, "end_ms": 40, "reason": "window-timeout"}
SUMMARY: Frame = {"succeeded_units": 2, "failed_units": 1, "gaps_truncated": False}


def truncated() -> Frame:
    return SUMMARY | {
        "failed_units": MAX_GAPS + 20,
        "gaps_truncated": True,
        "gaps": [GAP | {"start_ms": i, "end_ms": i + 1} for i in range(MAX_GAPS)],
    }


class CoverageTest(TestCase):
    def test_strict_summary_and_bounded_intervals(self) -> None:
        payload = SUMMARY | {"gaps": [GAP]}
        self.assertEqual(Coverage.model_validate(payload).model_dump(), payload)
        self.assertEqual(Coverage.model_validate(truncated()).model_dump(), truncated())
        for key in payload:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                Coverage.model_validate({k: v for k, v in payload.items() if k != key})
        for bad in (
            {"succeeded_units": 0},
            {"failed_units": 0},
            {"failed_units": 2**31},
            {"succeeded_units": True},
            {"failed_units": 1.0},
            {"gaps_truncated": 0},
            {"gaps_truncated": True},
            {"result_count": 1},
            {"gaps": None},
            {"gaps": [GAP, GAP | {"start_ms": 40, "end_ms": 60}]},
            {"failed_units": 2, "gaps": [GAP, GAP | {"start_ms": 39, "end_ms": 60}]},
            {"failed_units": 2, "gaps": [GAP, GAP | {"start_ms": 0, "end_ms": 10}]},
            truncated() | {"failed_units": MAX_GAPS},
            truncated()
            | {"gaps": truncated()["gaps"] + [GAP | {"start_ms": 140, "end_ms": 150}]},
        ):
            with self.subTest(fields=bad.keys()), self.assertRaises(ValueError):
                Coverage.model_validate(payload | bad)
        for fields in (
            {"start_ms": -1},
            {"start_ms": True},
            {"end_ms": 20},
            {"end_ms": "40"},
            {"reason": "a" * 65},
            {"reason": "private text"},
            {"message": "unexpected"},
        ):
            with self.subTest(gap=fields), self.assertRaises(ValueError):
                Coverage.model_validate(SUMMARY | {"gaps": [GAP | fields]})

    def test_point_and_submillisecond_input(self) -> None:
        raw = RawData.model_validate(
            metadata(b"")
            | {"user_id": 1, "uploaded_at": "2026-12-17T10:00:01Z", "ended_at": None}
        )
        Coverage.model_validate(SUMMARY | {"gaps": []}).check_source(raw)
        coverage = Coverage.model_validate(SUMMARY | {"gaps": [GAP]})
        with self.assertRaises(ValueError):
            coverage.check_source(raw)
        coverage.check_source(
            raw.model_copy(
                update={"ended_at": raw.started_at + timedelta(microseconds=39001)}
            )
        )
        with self.assertRaises(ValueError):
            coverage.check_source(
                raw.model_copy(
                    update={"ended_at": raw.started_at + timedelta(milliseconds=39)}
                )
            )


class PartialHistoryTest(LiveCase):
    def test_publish_summary_filter_replay_and_new_batch(self) -> None:
        path = API_PREFIX + "/processing"
        self.enable()
        self.upload()
        first = self.take()
        self.lane.fail(first, "processor-failed")
        request = {
            "request_id": str(uuid7()),
            "policy_revision": self.revision(),
            "processor": NAME,
            "raw_data_id": str(first.task.raw_data_id),
            "retry_processing_id": str(first.task.id),
        }

        def submit(body: Frame):
            return self.client.post(path, headers=self.headers, json=body)

        submit(request).raise_for_status()
        attempt = self.take()
        summary = truncated()
        self.assertTrue(
            complete(
                self.db,
                self.lane.run,
                attempt,
                [ROW],
                verified=True,
                current=lambda: True,
                coverage=Coverage.model_validate(summary),
            )
        )
        detail = submit(request).raise_for_status().json()
        self.assertEqual(
            (
                detail["status"],
                detail["result_count"],
                detail["failure"],
                detail["attempts"],
            ),
            ("partial", 1, None, 2),
        )
        self.assertEqual(detail["partial"], summary)
        self.assertEqual(
            submit(request | {"request_id": str(uuid7())}).status_code, 409
        )
        other = (
            submit(request | {"request_id": str(uuid7()), "retry_processing_id": None})
            .raise_for_status()
            .json()
        )
        self.assertNotEqual(other["id"], detail["id"])
        self.revoke()
        with TestClient(create_app(self.db, legacy_data_api=True)) as client:
            for prefix in (API_PREFIX, "/api/dev0-2"):
                url = prefix + "/processing"

                def get(route: str) -> Frame:
                    return (
                        client.get(route, headers=self.headers)
                        .raise_for_status()
                        .json()
                    )

                self.assertEqual(get(url + "/" + detail["id"]), detail)
                self.assertEqual(get(url + "?status=succeeded")["items"], [])
                (item,) = get(url + "?status=partial")["items"]
                self.assertEqual(
                    item,
                    detail
                    | {"partial": {k: v for k, v in summary.items() if k != "gaps"}},
                )
                (record,) = get(prefix + "/records?processing_id=" + detail["id"])[
                    "items"
                ]
                self.assertNotIn("partial", record)
                self.assertNotIn("coverage", record)
        with self.db.connect() as conn:
            conn.execute(
                "DELETE FROM records WHERE processing_id=%s", (attempt.task.id,)
            )
        self.assertEqual(
            history(self.db, 1, attempt.task.id).model_dump(mode="json"), detail
        )

    def test_failed_final_check_rolls_back_records_and_coverage(self) -> None:
        attempt = self.begin()
        coverage = Coverage.model_validate(SUMMARY | {"gaps": []})
        # 资格预检、插入前均通过，写完任务终态后立即失效。
        final = Mock(side_effect=[True, True, False])
        self.assertFalse(
            complete(
                self.db,
                self.lane.run,
                attempt,
                [ROW],
                verified=True,
                current=final,
                coverage=coverage,
            )
        )
        self.assertEqual(final.call_count, 3)
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT status, result_count, coverage,
                (SELECT count(*) FROM records WHERE processing_id=t.id) AS published
                FROM processing_tasks t WHERE id=%s""",
                (attempt.task.id,),
            ).fetchone()
        self.assertEqual(
            row,
            {
                "status": "running",
                "result_count": None,
                "coverage": None,
                "published": 0,
            },
        )
