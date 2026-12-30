"""Context 3.3：从受保护的应用回调查询本人记录的完整时间分布。"""

from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7

from psycopg.errors import QueryCanceled

from src.eupho_core.gateway.context import OPERATIONS
from src.eupho_core.modules.models import Object
from src.tenon_rpc import Rejected
from tests.test_app_processing import AppProcessingCase

METHOD = "record_histogram"
WINDOW: Object = {
    "start": "2026-12-17T10:00:00Z",
    "end": "2026-12-17T10:04:00Z",
    "interval_seconds": 60,
}


class HistogramContractTest(TestCase):
    def test_invalid_filters(self) -> None:
        for query in (
            *({k: v for k, v in WINDOW.items() if k != missing} for missing in WINDOW),
            *(WINDOW | {k: None} for k in WINDOW),
            *(
                WINDOW | {"interval_seconds": x}
                for x in (True, 0, -1, 86401, 1.0, "60")
            ),
            *(
                WINDOW | {"time_match": m}
                for m in ("overlaps", "ends_in", "contained_in")
            ),
            WINDOW | {"end": "2026-12-20T06:16:00.000001Z"},  # 4096 分钟再多一微秒
            WINDOW | {"start": "2026-12-17T10:00:00"},
            WINDOW | {"order": "asc"},
            WINDOW | {"sort_by": "started_at"},
            WINDOW | {"group_by": "type"},
            WINDOW | {"limit": 100},
            WINDOW | {"cursor": "position"},
            WINDOW | {"user_id": 2},
        ):
            with self.subTest(query=query), self.assertRaises(Rejected) as caught:
                OPERATIONS[METHOD].validate(
                    {"user_context": "test", "filter": query}, 3
                )
            self.assertEqual(caught.exception.kind, "invalid-input")


class HistogramTest(AppProcessingCase):
    def histogram(self, **changes: object) -> Object:
        return self.call("scan", METHOD, version="3.3", filter=WINDOW | changes)

    def insert_records(self, offsets_us: list[int]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO records(user_id, id, raw_data_id, producer, producer_version,
                    processing_id, started_at, ended_at, revision, type, evidence, content)
                SELECT 1, id, %s, 'lab.demo.main', '1', %s,
                    at_time, at_time + interval '1 day', revision, 'reading', 'observed', '合成内容'
                FROM (
                    SELECT id, revision, timestamptz '2026-12-17T10:00:00Z' + us * interval '1 microsecond' AS at_time
                    FROM unnest(%s::uuid[], %s::uuid[], %s::bigint[]) AS r(id, revision, us)
                ) AS samples""",
                (
                    self.raw_id,
                    uuid7(),
                    [uuid7() for _ in offsets_us],
                    [uuid7() for _ in offsets_us],
                    offsets_us,
                ),
            )

    def test_origin_edges_gaps_and_filters(self) -> None:
        # 原有 base 在起点前开始但与窗口重叠。新记录覆盖两端和桶边界。
        self.insert_records(
            [123456 + us for us in (0, 59999999, 60000000, 180000000, 180000001)]
        )
        bounds = {
            "start": "2026-12-17T18:00:00.123456+08:00",
            "end": "2026-12-17T10:03:00.123457Z",
        }
        result = self.histogram(**bounds)
        self.assertEqual(
            result,
            {
                "start": "2026-12-17T10:00:00.123456Z",
                "end": bounds["end"],
                "interval_seconds": 60,
                "total": 4,
                "counts": [2, 1, 0, 1],
            },
        )
        filters = bounds | {"time_match": "starts_in", "raw_data_id": self.raw_id}
        stats = self.call("scan", "record_stats", version="3.3", filter=filters)
        self.assertEqual(stats["total"], sum(result["counts"]))
        page = self.call("scan", "read_records", version="3.3", filter=filters)
        self.assertEqual(len(page["items"]), result["total"])
        one = self.histogram(**filters, ids=[page["items"][0]["id"]])
        self.assertEqual(one["counts"], [0, 0, 0, 1])
        self.assertEqual(self.histogram(**filters, type=["reading"]), result)
        # 改回整分钟起算，原先首桶末尾的记录落入第二桶。
        self.assertEqual(self.histogram(exclude_type=["base"])["counts"], [1, 2, 0, 2])
        self.assertEqual(
            self.histogram(type=["reading", "base"], exclude_type=["reading"])[
                "counts"
            ],
            [1, 0, 0, 0],
        )

    def test_dense_and_empty_days(self) -> None:
        self.insert_records([i % 1440 * 60_000_000 for i in range(3000)])
        result = self.histogram(end="2026-12-18T10:00:00Z", exclude_type=["base"])
        self.assertEqual(result["counts"], [3] * 120 + [2] * 1320)
        self.assertEqual(result["total"], 3000)
        for start, end, size in (
            ("2026-03-08T00:00:00-05:00", "2026-03-09T00:00:00-04:00", 1380),
            ("2026-11-01T00:00:00-04:00", "2026-11-02T00:00:00-05:00", 1500),
            ("2026-01-01T00:00:00Z", "2026-01-03T20:16:00Z", 4096),
        ):
            empty = self.histogram(start=start, end=end)
            self.assertEqual(empty["counts"], [0] * size)
            self.assertEqual(empty["total"], 0)
        day = self.histogram(end="2026-12-18T10:00:00Z", interval_seconds=86400)
        self.assertEqual(day["counts"], [3001])
        self.assertEqual(self.histogram(interval_seconds=86400)["counts"], [13])

    def test_access_version_and_errors(self) -> None:
        for export, version in (("metadata", "3.3"), ("scan", "3.2"), ("scan", "3.4")):
            self.assertEqual(
                self.call(export, METHOD, version=version, filter=WINDOW),
                {"rejected": "permission-denied"},
            )
        for end in (WINDOW["start"], "2026-12-17T09:59:59Z"):
            self.assertEqual(
                self.histogram(end=end), {"rejected": "invalid-time-range"}
            )
        self.assertEqual(
            self.call(
                "scan", METHOD, version="3.3", filter=WINDOW, interval_seconds=60
            ),
            {"rejected": "invalid-input"},
        )
        with patch(
            "src.eupho_core.gateway.context.record_histogram", side_effect=QueryCanceled
        ):
            self.assertEqual(self.histogram(), {"rejected": "service-unavailable"})
