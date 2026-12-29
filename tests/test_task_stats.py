"""批次 ID 筛选、历史游标和同条件的本人统计。"""

import json
from uuid import uuid4, uuid7

from src.eupho_core.common import API_PREFIX
from src.eupho_core.event_query import encode_cursor
from src.eupho_core.modules.models import Object
from src.eupho_core.processing.history_query import (
    TaskQuery,
    TaskStatsQuery,
    list_tasks,
    task_stats,
)
from tests.test_raw_api import UploadCase

TASKS = API_PREFIX + "/processing"
STATS = TASKS + "/stats"
NAME = "lab.one.main"
OTHER = "lab.two.main"


class TaskStatsTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.put(self.data).raise_for_status()
        self.ids = [str(uuid7()) for _ in range(4)]
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('beta','b','fixture')"
            )
            for i, (user, name, status) in enumerate(
                [
                    (1, NAME, "failed"),
                    (1, NAME, "cancelled"),
                    (1, OTHER, "failed"),
                    (2, NAME, "failed"),
                ]
            ):
                conn.execute(
                    """INSERT INTO processor_access(user_id,processor,enabled,policy_revision)
                       VALUES(%s,%s,false,%s) ON CONFLICT DO NOTHING""",
                    (user, name, uuid7()),
                )
                conn.execute(
                    """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
                       policy_revision,run_id,status,failure,created_at,updated_at)
                       VALUES(%s,%s,%s,%s,'v1',%s,%s,%s,%s,'2026-01-01T00:00:00Z','2026-01-02T00:00:00Z')""",
                    (
                        user,
                        self.ids[i],
                        self.data["id"],
                        name,
                        uuid7(),
                        uuid7(),
                        status,
                        "interrupted" if status == "failed" else None,
                    ),
                )

    def get(self, url: str, **params: object) -> Object:
        query: Object = params
        return (
            self.client.get(url, params=query, headers=self.headers)
            .raise_for_status()
            .json()
        )

    def test_intersection_and_account_scope(self) -> None:
        self.assertEqual(
            self.get(STATS),
            {"total": 3, "group_by": None, "groups": [], "truncated": False},
        )
        self.assertEqual(
            self.get(STATS, group_by="status")["groups"],
            [{"key": "failed", "count": 2}, {"key": "cancelled", "count": 1}],
        )
        self.assertEqual(
            self.get(STATS, ids=[self.ids[-1], str(uuid7())], group_by="processor"),
            {"total": 0, "group_by": "processor", "groups": [], "truncated": False},
        )
        filters: Object = {
            "ids": self.ids + self.ids[:1],
            "processor": NAME,
            "processor_version": "v1",
            "raw_data_id": self.data["id"],
            "status": ["failed", "queued"],
            "created_after": "2025-12-31T23:59:59Z",
            "updated_after": "2026-01-01T00:00:00Z",
        }
        self.assertEqual(
            [t["id"] for t in self.get(TASKS, **filters)["items"]], self.ids[:1]
        )
        query = filters | {"group_by": "processor"}
        result = self.get(STATS, **query)
        self.assertEqual(result["groups"], [{"key": NAME, "count": 1}])
        self.assertEqual(
            result,
            task_stats(self.db, 1, TaskStatsQuery.model_validate(query)).model_dump(),
        )
        for change in (
            {"ids": self.ids[1:]},
            {"processor_version": "v2"},
            {"created_after": "2026-01-01T00:00:00Z"},
            {"updated_after": "2026-01-02T00:00:00Z"},
        ):
            self.assertEqual(self.get(STATS, **(query | change))["total"], 0)
        self.assertEqual(task_stats(self.db, 1, TaskStatsQuery(ids=[])).total, 3)

    def test_cursor_set_normalization_and_old_scope(self) -> None:
        first = self.get(TASKS, ids=self.ids[:2], limit=1)
        token = first["next_cursor"]
        second = self.get(TASKS, ids=self.ids[1::-1] + self.ids[:1], cursor=token)
        self.assertEqual(
            [t["id"] for t in first["items"] + second["items"]], self.ids[1::-1]
        )
        for changed in ({}, {"ids": self.ids}):
            self.assertEqual(
                self.client.get(
                    TASKS, params={"cursor": token, **changed}, headers=self.headers
                ).status_code,
                422,
            )
        # 固定旧字段集合，不借助新模型生成游标作用域。
        old: Object = {
            "raw_data_id": None,
            "processor": None,
            "processor_version": None,
            "status": [],
            "created_after": None,
            "updated_after": None,
            "sort_by": "created_at",
            "order": "desc",
        }
        scope = json.dumps(
            ["processing", str(self.db.instance_id), 1, old], sort_keys=True
        ).encode()
        top = list_tasks(self.db, 1, TaskQuery(limit=1)).items[0]
        old_token = encode_cursor(self.db.cursor_key, scope, top.created_at, top.id)
        self.assertEqual(self.get(TASKS, limit=1)["next_cursor"], old_token)
        self.assertEqual(
            len(list_tasks(self.db, 1, TaskQuery(ids=[], cursor=old_token)).items), 2
        )

    def test_limits_and_validation(self) -> None:
        self.assertEqual(self.client.get(STATS).status_code, 401)
        for path in (STATS, TASKS):
            self.get(path, ids=self.ids[:1] * 100)
            for ids in ([str(uuid4())], [""], self.ids[:1] * 101):
                self.assertEqual(
                    self.client.get(
                        path, params={"ids": ids}, headers=self.headers
                    ).status_code,
                    422,
                )
            self.assertEqual(
                self.client.get(
                    path, params={"raw_data_id": str(uuid7())}, headers=self.headers
                ).status_code,
                404,
            )
        for key in ("sort_by", "order", "limit", "cursor", "user_id", "group_by"):
            self.assertEqual(
                self.client.get(
                    STATS, params={key: "1"}, headers=self.headers
                ).status_code,
                422,
            )

    def test_groups_truncated_not_total(self) -> None:
        names = [f"lab.group{i:03}.main" for i in range(100)]
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO processor_access(user_id,processor,enabled,policy_revision)
                   SELECT 1,name,false,%s FROM unnest(%s::text[]) AS name""",
                (uuid7(), names),
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id,status)
                   SELECT 1,id,%s,name,'v1',%s,%s,'cancelled' FROM unnest(%s::uuid[],%s::text[]) AS pairs(id,name)""",
                (self.data["id"], uuid7(), uuid7(), [uuid7() for _ in names], names),
            )
        result = self.get(STATS, group_by="processor")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["total"], 103)
        self.assertEqual([g["key"] for g in result["groups"]], [NAME, *names[:99]])
        self.assertFalse(
            self.get(STATS, group_by="processor", status="failed")["truncated"]
        )
