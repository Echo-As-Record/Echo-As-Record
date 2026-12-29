"""本人处理历史不依赖在线模块、现行授权、结果记录或旧批次的运行标记。"""

import hmac
import json
from base64 import urlsafe_b64encode
from datetime import UTC, datetime, timedelta
from uuid import uuid7

from src.eupho_core.raw_data.query import RawQuery
from src.eupho_core.records.models import RecordQuery
from src.tenon_rpc import Frame
from tests import test_raw_api
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer

PATH = "/api/dev0-3/processing"
PROCESSOR = "lab.meter.main"
OFFLINE = "lab.offline.main"
STATES = ["queued", "running", "succeeded", "failed", "cancelled", "rejected"]
CREATED = datetime(2026, 12, 1, tzinfo=UTC)


class ProcessingHistoryTest(test_raw_api.UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.put(self.data).raise_for_status()
        self.source = str(self.data["id"])
        self.missing = str(uuid7())
        self.ids = sorted(str(uuid7()) for _ in STATES)
        revision, run = uuid7(), uuid7()
        with self.db.connect() as conn:
            for name in (PROCESSOR, OFFLINE, "lab.other.main"):
                conn.execute(
                    """INSERT INTO processor_access(user_id,processor,enabled,policy_revision)
                       VALUES(1,%s,false,%s)""",
                    (name, uuid7()),
                )
            for i, state in enumerate(STATES):
                # 创建时间相同；最后两次状态变更也同一时刻。失败批次来自缺少副本的旧历史。
                processor = {"failed": OFFLINE, "running": "lab.other.main"}.get(
                    state, PROCESSOR
                )
                conn.execute(
                    """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
                       policy_revision,status,attempts,claim_id,lease_until,result_count,failure,
                       created_at,updated_at,run_id,rejection_reason,rejection_message)
                       VALUES(1,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        self.ids[i],
                        self.missing if state == "failed" else self.source,
                        processor,
                        "1.0.0" if i < 3 else "2.0.0",
                        revision,
                        state,
                        0 if state == "queued" else 1,
                        uuid7() if state == "running" else None,
                        CREATED + timedelta(days=1) if state == "running" else None,
                        0 if state == "succeeded" else None,
                        "interrupted" if state == "failed" else None,
                        CREATED,
                        CREATED + timedelta(seconds=[0, 4, 2, 1, 5, 5][i]),
                        run,
                        "unsupported" if state == "rejected" else None,
                        "暂不支持" if state == "rejected" else None,
                    ),
                )

    def page(self, **params: object) -> Frame:
        query: Frame = params
        return (
            self.client.get(PATH, headers=self.headers, params=query)
            .raise_for_status()
            .json()
        )

    def test_all_states_without_online_grant_or_record(self) -> None:
        self.assertEqual(self.client.get(PATH).status_code, 401)
        page = self.page()
        self.assertEqual(set(page), {"items", "next_cursor"})
        self.assertIsNone(page["next_cursor"])
        self.assertEqual([row["id"] for row in page["items"]], self.ids[::-1])
        self.assertEqual([row["status"] for row in page["items"]], STATES[::-1])
        for row in page["items"]:
            self.assertEqual(
                row, self.client.get(f"{PATH}/{row['id']}", headers=self.headers).json()
            )
            self.assertFalse(
                {"user_id", "run_id", "claim_id", "lease_until", "policy_revision"}
                & row.keys()
            )
            self.assertEqual("rejection" in row, row["status"] == "rejected")
        self.assertEqual(
            page["items"][0]["rejection"],
            {"reason": "unsupported", "message": "暂不支持"},
        )
        self.assertEqual(self.page(status="succeeded")["items"][0]["result_count"], 0)
        (legacy,) = self.page(processor=OFFLINE)["items"]
        self.assertEqual(legacy["raw_data_id"], self.missing)
        self.assertEqual(
            self.client.get(
                PATH, headers=self.headers, params={"raw_data_id": self.missing}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.page(raw_data_id=self.source, processor=OFFLINE),
            {"items": [], "next_cursor": None},
        )

    def test_time_bounds_scope_and_tie_breaks(self) -> None:
        self.assertEqual(self.page(created_after=CREATED.isoformat())["items"], [])
        selected = self.page(
            raw_data_id=self.source,
            processor=PROCESSOR,
            processor_version="2.0.0",
            status=["cancelled", "rejected", "queued"],
            created_after="2026-11-30T23:59:59Z",
            updated_after="2026-12-01T00:00:04Z",
            order="asc",
            sort_by="updated_at",
        )
        self.assertEqual([r["id"] for r in selected["items"]], self.ids[4:])
        self.assertEqual(self.page(updated_after="2026-12-01T00:00:05Z")["items"], [])
        self.assertEqual(
            [r["id"] for r in self.page(processor_version="1.0.0")["items"]],
            self.ids[2::-1],
        )
        for column, indices in (
            ("created_at", [0, 1, 2, 3, 4, 5]),
            ("updated_at", [0, 3, 2, 1, 4, 5]),
        ):
            for order in ("asc", "desc"):
                with self.subTest(column=column, order=order):
                    first = self.page(sort_by=column, order=order, limit=1)
                    self.assertIsNotNone(first["next_cursor"])
                    rest = self.page(
                        sort_by=column,
                        order=order,
                        limit=100,
                        cursor=first["next_cursor"],
                    )
                    self.assertIsNone(rest["next_cursor"])
                    expected = indices if order == "asc" else indices[::-1]
                    self.assertEqual(
                        [r["id"] for r in first["items"] + rest["items"]],
                        [self.ids[i] for i in expected],
                    )

    def test_cursor_binds_account_filters_and_sort_but_not_status_order_or_limit(
        self,
    ) -> None:
        filters: Frame = {
            "status": ["rejected", "cancelled"],
            "created_after": "2026-11-30T23:59:59Z",
        }
        token = self.page(**filters, limit=1)["next_cursor"]
        self.assertIsNotNone(token)
        second = self.page(
            status=["cancelled", "rejected", "cancelled"],
            created_after="2026-12-01T07:59:59+08:00",
            cursor=token,
        )
        self.assertEqual([t["status"] for t in second["items"]], ["cancelled"])
        params = filters | {"cursor": token}
        for change in (
            {"status": "cancelled"},
            {"processor": PROCESSOR},
            {"processor_version": "2.0.0"},
            {"raw_data_id": self.source},
            {"sort_by": "updated_at"},
            {"order": "asc"},
            {"created_after": "2026-11-29T00:00:00Z"},
            {"updated_after": CREATED.isoformat()},
            {"cursor": token + "!"},
            {"cursor": "x" * 257},
            {"cursor": "非法"},
        ):
            with self.subTest(change=change):
                bad = self.client.get(
                    PATH, headers=self.headers, params=params | change
                )
                self.assertEqual(bad.status_code, 422)
                self.assertTrue(bad.json()["type"].endswith("/invalid-cursor"))
        account = ACCOUNT | {"username": "beta"}
        self.client.post(REGISTER, json=account).raise_for_status()
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | account)
            .raise_for_status()
            .json()["access_token"]
        )
        self.assertEqual(
            self.client.get(PATH, headers=other).json(),
            {"items": [], "next_cursor": None},
        )
        self.assertEqual(
            self.client.get(PATH, headers=other, params=params).status_code, 422
        )
        self.assertEqual(
            self.client.get(
                PATH, headers=other, params={"raw_data_id": self.source}
            ).status_code,
            404,
        )

    def test_event_cursor_encoding_is_unchanged_and_not_interchangeable(self) -> None:
        self.put(test_raw_api.capture(test_raw_api.SAMPLE)).raise_for_status()
        task_cursor = self.page(limit=1)["next_cursor"]
        for collection, query in (("records", RecordQuery()), ("raw-data", RawQuery())):
            url = f"/api/dev0-3/{collection}"
            first = (
                self.client.get(url, headers=self.headers, params={"limit": 1})
                .raise_for_status()
                .json()
            )
            (row,) = first["items"]
            # 以旧签名的原始字节构造已签发游标，不调用新的编解码函数。
            # 旧版没有 exclude_type 和 ids，未指定格式为 null。
            filters = query.model_dump(
                mode="json", exclude={"limit", "cursor", "exclude_type", "ids"}
            )
            if collection == "records":
                filters["format"] = None
            scope = json.dumps([collection, 1, filters], sort_keys=True).encode()
            position = f"{datetime.fromisoformat(row['started_at']).isoformat()},{row['id']}".encode()
            signature = hmac.digest(
                self.db.cursor_key, scope + b"\0" + position, "sha256"
            )
            old = urlsafe_b64encode(position + signature).decode()
            self.assertEqual(first["next_cursor"], old)
            self.assertEqual(
                self.client.get(
                    url, headers=self.headers, params={"cursor": old}
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.get(
                    PATH, headers=self.headers, params={"cursor": old}
                ).status_code,
                422,
            )
            self.assertEqual(
                self.client.get(
                    url, headers=self.headers, params={"cursor": task_cursor}
                ).status_code,
                422,
            )

    def test_default_page_size_and_strict_filters(self) -> None:
        with self.db.connect() as conn:
            for _ in range(15):
                conn.execute(
                    """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id,status)
                    VALUES(1,%s,%s,%s,'1.0.0',%s,%s,'cancelled')""",
                    (uuid7(), self.source, PROCESSOR, uuid7(), uuid7()),
                )
        page = self.page()
        self.assertEqual(len(page["items"]), 20)
        self.assertEqual(len(self.page(cursor=page["next_cursor"])["items"]), 1)
        for params in (
            {"limit": "0"},
            {"limit": "101"},
            {"order": "newest"},
            {"sort_by": "id"},
            {"status": "other"},
            {"created_after": "2026-12-01"},
            {"updated_after": "2026-12-01T00:00:00"},
            {"processor": "lab"},
            {"processor_version": ""},
            {"user_id": "1"},
            {"raw_data_id": "bad"},
        ):
            self.assertEqual(
                self.client.get(PATH, headers=self.headers, params=params).status_code,
                422,
            )
