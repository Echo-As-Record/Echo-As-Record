"""合成收件、记录管理和隔离。结构化用例由测试夹具模拟未来的任务提交，不开放创建 API。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid7

from fastapi.testclient import TestClient
from httpx2 import Response
from psycopg.types.json import Json

from src.eupho_core.records.models import Data
from src.eupho_core.records.storage import register_format
from tests.support import app
from tests.test_auth import admin_headers
from tests.test_raw_api import ROOT as RAW
from tests.test_raw_api import SAMPLE, UploadCase

ROOT = "/api/dev0-3/records"


class RecordContractTest(TestCase):
    def test_only_authenticated_read_edit_delete(self) -> None:
        schema = app.openapi()
        record = schema["components"]["schemas"]["Record"]
        self.assertEqual(record["properties"]["user_id"]["maximum"], 2**63 - 1)
        self.assertEqual(set(record["required"]), set(record["properties"]))
        self.assertEqual(set(schema["paths"][ROOT]), {"get"})

        def parameters(path: str) -> dict[str, str]:
            return {
                p["name"]: p["schema"]["type"]
                for p in schema["paths"][path]["get"]["parameters"]
                if p["name"] == "exclude_type"
            }

        self.assertEqual(parameters(ROOT), {"exclude_type": "array"})
        self.assertNotIn("exclude_type", parameters(RAW))
        paths = schema["paths"][ROOT + "/{record_id}"]
        self.assertEqual(set(paths), {"get", "patch", "delete"})
        for name, operation in paths.items():
            self.assertTrue(operation["security"])
            if name != "get":
                self.assertIn("409", operation["responses"])
                self.assertIn(
                    "base_revision",
                    [p["name"] for p in operation["parameters"] if p["required"]],
                )
        self.assertNotIn("content", paths["delete"]["responses"]["204"])
        with TestClient(app) as client:
            self.assertEqual(client.get(ROOT).status_code, 503)
            self.assertEqual(
                client.patch(f"{ROOT}/{uuid7()}", content=b"invalid").status_code, 503
            )


class RecordApiTest(UploadCase):
    def page(self, **params: str) -> Response:
        return self.client.get(ROOT, headers=self.headers, params=params)

    def test_edit_and_delete_independent_of_retry(self) -> None:
        receipt = self.put(self.data).raise_for_status().json()
        (base,) = self.page().json()["items"]
        self.assertEqual(UUID(base["id"]).version, 7)
        self.assertNotEqual(base["id"], self.data["id"])
        self.assertEqual(base["raw_data_id"], self.data["id"])
        self.assertIn("imu", base["content"])
        self.assertNotIn("合成", base["content"])
        self.assertEqual(base["evidence"], "observed")
        self.assertEqual(base["created_at"], base["updated_at"])
        self.assertEqual(base["started_at"], "2026-12-17T10:00:00.000000Z")
        self.assertEqual(
            [base[k] for k in ("processing_id", "format", "data")], [None] * 3
        )
        path = f"{ROOT}/{base['id']}"
        detail = self.client.get(path, headers=self.headers)
        self.assertEqual(detail.json(), base)
        self.assertIn("no-store", detail.headers["Cache-Control"])
        url = f"{path}?base_revision={base['revision']}"
        change = {
            "content": "修正后的个人陈述。",
            "started_at": "2026-12-19T08:00:00+08:00",
            "ended_at": None,
            "timezone": None,
        }
        updated = (
            self.client.patch(url, headers=self.headers, json=change)
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            updated,
            base
            | change
            | {
                "evidence": "user_stated",
                "started_at": "2026-12-19T00:00:00.000000Z",
                "revision": updated["revision"],
                "updated_at": updated["updated_at"],
            },
        )
        self.assertGreater(updated["updated_at"], base["updated_at"])
        self.assertNotEqual(updated["revision"], base["revision"])
        self.assertEqual(self.put(self.data).json(), receipt)
        self.assertEqual(
            self.page(updated_after=base["updated_at"], evidence="user_stated").json()[
                "items"
            ],
            [updated],
        )
        self.assertFalse(self.page(updated_after=updated["updated_at"]).json()["items"])
        self.assertEqual(self.client.delete(url, headers=self.headers).status_code, 409)
        url = f"{path}?base_revision={updated['revision']}"
        deleted = self.client.delete(url, headers=self.headers)
        self.assertEqual((deleted.status_code, deleted.content), (204, b""))
        self.assertEqual(self.client.delete(url, headers=self.headers).status_code, 404)
        self.assertEqual(self.put(self.data).json(), receipt)
        self.assertEqual(self.page().json(), {"items": [], "next_cursor": None})
        self.assertEqual(
            self.client.get(self.path + "/file", headers=self.headers).content, SAMPLE
        )

    def test_no_external_creation_or_cross_account_access(self) -> None:
        self.assertEqual(
            self.client.post(ROOT, headers=self.headers, json={}).status_code, 405
        )
        self.put(self.data).raise_for_status()
        (base,) = self.page().json()["items"]
        other = admin_headers(self.db, self.client)
        self.assertEqual(self.client.get(ROOT, headers=other).json()["items"], [])
        path = f"{ROOT}/{base['id']}"
        url = f"{path}?base_revision={base['revision']}"
        for headers, status in ((other, 404), ({}, 401)):
            for res in (
                self.client.get(path, headers=headers),
                self.client.patch(url, headers=headers, json={"content": "另一用户"}),
                self.client.delete(url, headers=headers),
            ):
                self.assertEqual(res.status_code, status)
                self.assertNotIn(base["content"], res.text)
        self.put(self.data, headers=other).raise_for_status()
        (another,) = self.client.get(ROOT, headers=other).json()["items"]
        self.assertNotEqual(another["id"], base["id"])
        self.assertEqual(self.page().json()["items"], [base])

    def test_validation_and_bounded_writes(self) -> None:
        self.put(self.data).raise_for_status()
        (base,) = self.page().json()["items"]
        path = f"{ROOT}/{base['id']}"
        url = f"{path}?base_revision={base['revision']}"
        invalid: list[Data] = [
            {},
            {"content": None},
            {"content": "  "},
            {"content": "\x00"},
            {"content": "汉" * 22000},
            {"started_at": None},
            {"ended_at": base["started_at"]},
            {"timezone": "unknown"},
            {"data": {}},
            {"content": "x", "data": {}},
            {"user_id": 1},
            {"producer": "other"},
            {"evidence": "computed"},
            {"raw_data_id": str(uuid7())},
        ]
        for body in invalid:
            with self.subTest(fields=list(body)):
                res = self.client.patch(url, headers=self.headers, json=body)
                self.assertEqual(res.status_code, 422)
                self.assertEqual(
                    res.headers["content-type"], "application/problem+json"
                )
        self.assertEqual(
            self.client.delete(path, headers=self.headers).status_code, 422
        )
        self.assertEqual(
            self.client.delete(
                url + "&base_revision=" + base["revision"], headers=self.headers
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.patch(url, headers=self.headers, content=b"{}").status_code, 415
        )
        self.assertEqual(
            self.client.patch(
                url, headers=self.headers, json={"content": "x" * 524288}
            ).status_code,
            413,
        )
        self.assertEqual(self.page().json()["items"], [base])

    def test_concurrent_edits_only_one_wins(self) -> None:
        self.put(self.data).raise_for_status()
        (base,) = self.page().json()["items"]
        start = Barrier(2, timeout=10)

        def write(text: str) -> Response:
            start.wait()
            return self.client.patch(
                f"{ROOT}/{base['id']}?base_revision={base['revision']}",
                headers=self.headers,
                json={"content": text},
            )

        with ThreadPoolExecutor(2) as pool:
            winner, stale = sorted(
                pool.map(write, ["甲", "乙"]), key=lambda r: r.status_code
            )
        self.assertEqual((winner.status_code, stale.status_code), (200, 409))
        self.assertTrue(stale.json()["type"].endswith("/record-conflict"))
        self.assertEqual(self.page().json()["items"], [winner.json()])

    def test_failure_to_insert_base_rolls_back_upload(self) -> None:
        with (
            patch(
                "src.eupho_core.raw_data.storage.insert_base",
                side_effect=RuntimeError("fixture"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.put(self.data)
        self.assertFalse(self.page().json()["items"])
        self.assertEqual(
            self.client.get(self.path, headers=self.headers).status_code, 404
        )
        self.assertEqual(self.put(self.data).status_code, 201)
        self.assertEqual(len(self.page().json()["items"]), 1)

    def test_interval_boundaries_stable_order_and_cursor_scope(self) -> None:
        for end in (None, "2026-12-17T10:00:01Z", "2026-12-18T10:00:00Z"):
            self.put(
                self.data | {"id": str(uuid7()), "ended_at": end}
            ).raise_for_status()
        start, end = "2026-12-17T10:00:00Z", "2026-12-17T10:00:01Z"
        for mode, n in (
            ("overlaps", 3),
            ("starts_in", 3),
            ("ends_in", 1),
            ("contained_in", 2),
        ):
            self.assertEqual(
                len(self.page(start=start, end=end, time_match=mode).json()["items"]), n
            )
        self.assertEqual(len(self.page(start=end).json()["items"]), 1)
        for invalid in (
            {"end": start, "start": start},
            {"user_id": "1"},
            {"limit": "101"},
            {"exclude_type": "INVALID"},
            {"sort_by": "uploaded_at"},
        ):
            self.assertEqual(self.page(**invalid).status_code, 422)
        page = self.page(limit="1").json()
        cursor = page["next_cursor"]
        rest = self.page(limit="2", cursor=cursor).json()
        self.assertIsNone(rest["next_cursor"])
        rows = page["items"] + rest["items"]
        self.assertEqual(len({r["id"] for r in rows}), 3)
        self.assertEqual(rows, sorted(rows, key=lambda r: r["id"], reverse=True))
        self.assertEqual(self.page(order="asc").json()["items"], rows[::-1])
        self.assertEqual(
            self.page(raw_data_id=rows[0]["raw_data_id"]).json()["items"], rows[:1]
        )
        for sort in ("updated_at", "created_at"):
            self.assertEqual(
                len(
                    self.page(sort_by=sort, producer="eupho.core.main").json()["items"]
                ),
                3,
            )
        for changed in (
            {"order": "asc"},
            {"type": "base"},
            {"exclude_type": "base"},
            {"updated_after": start},
            {"producer": "other"},
        ):
            self.assertEqual(self.page(cursor=cursor, **changed).status_code, 422)
        self.assertEqual(
            self.client.get(
                RAW, headers=self.headers, params={"cursor": cursor}
            ).status_code,
            422,
        )
        other = admin_headers(self.db, self.client)
        self.assertEqual(
            self.client.get(ROOT, headers=other, params={"cursor": cursor}).status_code,
            422,
        )

    def test_exclude_types_before_paging_and_bind_set_to_cursor(self) -> None:
        self.put(self.data).raise_for_status()
        # 基础记录排在最前面；若先分页后过滤，第一页将为空。
        with self.db.connect() as conn:
            for kind in ("reading", "note", "reading"):
                conn.execute(
                    """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,
                       processing_id,started_at,revision,type,evidence,content)
                       VALUES (1,%s,%s,'demo.source.main','1',%s,'2026-01-01Z',%s,%s,'computed','x')""",
                    (uuid7(), self.data["id"], uuid7(), uuid7(), kind),
                )
        visible = self.page(exclude_type="base").raise_for_status().json()["items"]
        self.assertEqual([r["type"] for r in visible], ["reading", "note", "reading"])
        self.assertEqual(
            self.page(type="base", exclude_type="base").json(),
            {"items": [], "next_cursor": None},
        )
        first = (
            self.client.get(
                ROOT + "?exclude_type=base&exclude_type=note&limit=1",
                headers=self.headers,
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(first["items"], visible[:1])
        cursor = first["next_cursor"]
        self.assertIsNotNone(cursor)
        self.assertEqual(self.page(cursor=cursor, exclude_type="base").status_code, 422)
        last = (
            self.client.get(
                ROOT,
                headers=self.headers,
                params={
                    "exclude_type": ["note", "base", "note"],
                    "cursor": cursor,
                },
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(last, {"items": visible[2:], "next_cursor": None})

    def test_registered_format_edit_preserves_source_and_other_batches(self) -> None:
        self.put(self.data).raise_for_status()
        name = "example.reading.v1"
        schema: Data = {
            "type": "object",
            "properties": {"count": {"type": "integer", "minimum": 0}},
            "required": ["count"],
            "additionalProperties": False,
        }
        template = "共 {count} 次。"
        batches = [uuid7(), uuid7()]
        with self.db.connect() as conn:
            register_format(conn, name, schema, template)
            register_format(conn, name, schema, template)
            with self.assertRaises(ValueError):
                register_format(conn, name, schema, "其他模板。")
            for batch in batches:
                conn.execute(
                    """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,processing_id,
                    started_at,revision,type,evidence,content,format,data)
                    VALUES (1,%s,%s,'demo.source.main','1.0.0',%s,now(),%s,'reading','computed','共 1 次。',%s,%s)""",
                    (
                        uuid7(),
                        self.data["id"],
                        batch,
                        uuid7(),
                        name,
                        Json({"count": 1}),
                    ),
                )
        (first,) = self.page(processing_id=str(batches[0])).json()["items"]
        url = f"{ROOT}/{first['id']}?base_revision={first['revision']}"
        for body in (
            {"content": "不能覆盖。"},
            {"data": {"count": -1}},
            {"data": {"count": True}},
        ):
            self.assertEqual(
                self.client.patch(url, headers=self.headers, json=body).status_code, 422
            )
        edited = (
            self.client.patch(url, headers=self.headers, json={"data": {"count": 2}})
            .raise_for_status()
            .json()
        )
        self.assertEqual(edited["content"], "共 2 次。")
        self.assertEqual(edited["data"], {"count": 2})
        self.assertEqual(edited["evidence"], "user_stated")
        for key in (
            "id",
            "raw_data_id",
            "processing_id",
            "producer",
            "producer_version",
            "format",
            "created_at",
        ):
            self.assertEqual(edited[key], first[key])
        self.assertEqual(len(self.page(format=name).json()["items"]), 2)
        self.assertEqual(len(self.page(evidence="computed").json()["items"]), 1)
        self.assertEqual(
            self.page(type="base").json()["items"][0]["evidence"], "observed"
        )
