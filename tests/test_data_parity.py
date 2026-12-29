"""HTTP 和 Context 3.2 共用的记录/原件语义与动态授权目录。"""

import asyncio
from typing import Any, get_args
from unittest.mock import patch
from uuid import uuid7

from psycopg.types.json import Json

from src.eupho_core.common import API_PREFIX
from src.eupho_core.modules.description import parse_app
from src.eupho_core.modules.models import AppCall, Object, Permission
from src.eupho_core.records.models import Data
from src.eupho_core.records.storage import register_format
from src.tenon_rpc import Rejected
from tests.test_app_processing import AppProcessingCase
from tests.test_apps import BINDING, MODULES, request, rpc, sample
from tests.test_auth import admin_headers

RECORDS = API_PREFIX + "/records"
RAW = API_PREFIX + "/raw-data"
FORMATS = API_PREFIX + "/record-formats/"
NAMES = ["lab.measure.v1", "lab.measure.v2"]
SCHEMA: Data = {
    "type": "object",
    "properties": {"count": {"type": "integer", "minimum": 0}},
    "required": ["count"],
    "additionalProperties": False,
}


class DataParityTest(AppProcessingCase):
    def setUp(self) -> None:
        super().setUp()
        app = sample()
        app["exports"].update(
            {
                "edit": {"permissions": ["records.read", "records.update"]},
                "remove": {"permissions": ["records.delete"]},
                "sources": {"permissions": ["raw_data.read_metadata"]},
                "tasks": {"permissions": ["processing.read"]},
            }
        )
        permissions = [
            "records.read",
            "records.update",
            "records.delete",
            "raw_data.read_metadata",
            "processing.read",
        ]
        app["requested_permissions"] = permissions
        self.connect(None)
        self.connect(app)
        self.app = self.change(self.entry(), True, permissions)
        self.ids = [str(uuid7()), str(uuid7())]
        with self.db.connect() as conn:
            for name, key in zip(NAMES, self.ids, strict=True):
                register_format(conn, name, SCHEMA, "合计 {count} 条。")
                conn.execute(
                    """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,processing_id,
                  started_at,revision,type,evidence,content,format,data) VALUES
                  (1,%s,%s,'demo.count.main','1',%s,'2026-12-16T00:00:00Z',%s,'reading','computed','合计 1 条。',%s,%s)""",
                    (key, self.raw_id, uuid7(), uuid7(), name, Json({"count": 1})),
                )

    def get(self, path: str, **params: Any) -> Object:
        return (
            self.client.get(path, headers=self.headers, params=params)
            .raise_for_status()
            .json()
        )

    def read(self, method: str, **args: object) -> Object:
        return self.call("scan", method, version="3.2", **args)

    def test_definitions_are_core_owned_and_complete(self) -> None:
        result = self.get(MODULES)
        definitions = result["permission_definitions"]
        self.assertEqual(set(definitions), set(get_args(Permission)))
        self.assertEqual(len(definitions), 11)
        for key, definition in definitions.items():
            self.assertEqual(definition["id"], key)
            self.assertTrue(
                all(definition[k] for k in ("name", "description", "category", "risk"))
            )
            self.assertEqual(definition["requires_scopes"], key == "data.egress")
        self.assertEqual(definitions["records.delete"]["risk"], "destructive")
        self.assertNotIn("raw_data.create", result["modules"][0]["granted_permissions"])
        with self.assertRaises(ValueError):
            parse_app(BINDING, sample() | {"permission_definitions": Object()})
        self.connect(None)
        self.assertEqual(
            self.get(MODULES), {"modules": [], "permission_definitions": definitions}
        )

    def test_format_catalog_and_details_are_account_scoped(self) -> None:
        types = self.get(RECORDS + "/types")
        self.assertEqual(types, {"items": ["base", "reading"], "next_cursor": None})
        self.assertEqual(self.read("read_record_types"), types)
        first = self.get(RECORDS + "/formats", limit=1)
        self.assertEqual(first["items"], NAMES[:1])
        self.assertEqual(
            self.read("read_record_formats", filter={"cursor": first["next_cursor"]}),
            {"items": NAMES[1:], "next_cursor": None},
        )
        self.assertEqual(
            self.read("read_record_types", filter={"cursor": first["next_cursor"]}),
            {"rejected": "invalid-cursor"},
        )
        expected = {
            "format": NAMES[0],
            "schema": SCHEMA,
            "template": "合计 {count} 条。",
        }
        self.assertEqual(self.get(FORMATS + NAMES[0]), expected)
        self.assertEqual(self.read("get_record_format", format=NAMES[0]), expected)
        other = admin_headers(self.db, self.client)
        self.assertEqual(
            self.client.get(RECORDS + "/formats", headers=other).json()["items"], []
        )
        self.assertEqual(
            self.client.get(FORMATS + NAMES[0], headers=other).status_code, 404
        )
        self.assertEqual(
            self.client.get(
                RECORDS + "/formats",
                headers=other,
                params={"cursor": first["next_cursor"]},
            ).status_code,
            422,
        )
        self.assertEqual(
            self.read("get_record_format", format="unknown.name.v1"),
            {"rejected": "not-found"},
        )

    def test_multi_filters_pagination_and_statistics(self) -> None:
        first = self.get(RECORDS, ids=self.ids, format=NAMES, limit=1)
        self.assertEqual(first["items"][0]["id"], self.ids[1])
        self.assertIsNotNone(first["next_cursor"])
        rest = self.read(
            "read_records",
            filter={
                "ids": self.ids[::-1] + self.ids,
                "format": NAMES[::-1],
                "cursor": first["next_cursor"],
            },
        )
        self.assertEqual([r["id"] for r in rest["items"]], self.ids[:1])
        self.assertEqual(
            self.client.get(
                RECORDS,
                headers=self.headers,
                params={"ids": self.ids, "cursor": first["next_cursor"]},
            ).status_code,
            422,
        )
        legacy = self.call("scan", "read_records", filter={"format": NAMES[0]})
        self.assertEqual(legacy["items"], rest["items"])
        self.assertEqual(
            self.call("scan", "read_records", filter={"format": NAMES}),
            {"rejected": "invalid-input"},
        )
        filters = {
            "ids": self.ids,
            "format": NAMES,
            "exclude_type": ["base"],
            "group_by": "type",
        }
        stats = self.get(RECORDS + "/stats", **filters)
        self.assertEqual(
            stats,
            {
                "total": 2,
                "group_by": "type",
                "groups": [{"key": "reading", "count": 2}],
                "truncated": False,
            },
        )
        self.assertEqual(self.read("record_stats", filter=filters), stats)
        self.assertEqual(
            self.get(RECORDS + "/stats", start="2026-12-17T00:00:00Z")["total"], 1
        )
        self.assertEqual(
            self.get(RECORDS + "/stats", ids=[str(uuid7())], group_by="format")[
                "groups"
            ],
            [],
        )
        self.assertEqual(
            self.get(RECORDS + "/stats", group_by="format")["groups"][-1],
            {"key": None, "count": 1},
        )
        self.put(self.data | {"id": str(uuid7())}).raise_for_status()
        originals = self.get(RAW, ids=[self.raw_id, str(uuid7())])
        self.assertEqual([x["id"] for x in originals["items"]], [self.raw_id])
        raw_filter = {"ids": [self.raw_id], "group_by": "media_type"}
        total = self.call("sources", "raw_data_stats", version="3.2", filter=raw_filter)
        self.assertEqual(total, self.get(RAW + "/stats", **raw_filter))
        self.assertEqual(total["groups"], [{"key": "text/csv", "count": 1}])
        self.assertEqual(
            self.call("tasks", "processing_stats", version="3.2", filter={})["total"], 0
        )
        for path in (RECORDS, RAW):
            for query in ({"ids": [str(uuid7())] * 101}, {"ids": ["bad"]}):
                self.assertEqual(
                    self.client.get(
                        path, headers=self.headers, params=query
                    ).status_code,
                    422,
                )
            for invalid in (
                "group_by=user_id",
                "limit=10",
                "cursor=bad",
                "start=2026-01-05T00:00:00Z&end=2026-01-04T00:00:00Z",
            ):
                self.assertEqual(
                    self.client.get(
                        path + "/stats?" + invalid, headers=self.headers
                    ).status_code,
                    422,
                )

    def test_write_intent_revision_and_permissions(self) -> None:
        record = self.read("get_record", record_id=self.ids[0])
        self.assertNotIn("user_id", record)
        target: Object = {
            "record_id": self.ids[0],
            "base_revision": record["revision"],
            "confirmed": True,
        }
        edit: Object = target | {"changes": {"data": {"count": 8}}}
        denied = {"rejected": "permission-denied"}
        self.assertEqual(self.call("edit", "update_record", **edit), denied)
        self.assertEqual(self.read("update_record", **edit), denied)
        self.assertEqual(self.read("delete_record", **target), denied)
        for bad in (False, 1, "true", None):
            self.assertEqual(
                self.call(
                    "edit",
                    "update_record",
                    version="3.2",
                    **(edit | {"confirmed": bad}),
                ),
                {"rejected": "invalid-input"},
            )
        updated = self.call("edit", "update_record", version="3.2", **edit)
        self.assertEqual(updated["content"], "合计 8 条。")
        self.assertEqual(updated["evidence"], "user_stated")
        self.assertNotIn("user_id", updated)
        self.assertEqual(
            self.get(RECORDS + "/" + self.ids[0]), updated | {"user_id": 1}
        )
        self.assertEqual(
            self.call("remove", "delete_record", version="3.2", **target),
            {"rejected": "record-conflict"},
        )
        target["base_revision"] = updated["revision"]
        self.assertEqual(
            self.call("remove", "delete_record", version="3.2", **target), {}
        )
        self.assertEqual(
            self.read("get_record", record_id=self.ids[0]), {"rejected": "not-found"}
        )
        self.assertEqual(
            self.read("get_record_format", format=NAMES[0]), {"rejected": "not-found"}
        )
        self.assertEqual(self.get(RAW + "/stats")["total"], 1)


class AdvancedContextTest(AppProcessingCase):
    def test_retry_and_reprocess_are_separate_and_replayable(self) -> None:
        from tests.test_live_tasks import NAME

        batch_path = API_PREFIX + "/processing/batch"
        revision = self.approve()
        started = self.call(
            "submit",
            "submit_processing",
            request={
                "raw_data_id": self.raw_id,
                "processor": NAME,
                "request_id": str(uuid7()),
                "policy_revision": revision,
                "retry_processing_id": None,
            },
        )
        first_id = started["id"]
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET status='failed',failure='interrupted' WHERE id=%s",
                (first_id,),
            )
        retry = {"mode": "retry", "processor": NAME, "processing_ids": [first_id]}
        self.assertEqual(
            self.call("preview", "preview_processing_batch", request=retry),
            {"rejected": "invalid-input"},
        )
        plan = self.call(
            "preview", "preview_processing_batch", version="3.2", request=retry
        )
        self.assertEqual(plan["count"], 1)

        def confirm(preview: Object) -> Object:
            return {key: preview[key] for key in ("mode", "items", "preview_token")} | {
                "confirmed": True,
                "confirmed_count": preview["count"],
            }

        body = confirm(plan)
        self.assertEqual(
            self.call(
                "batch",
                "submit_processing_batch",
                version="3.2",
                request=body | {"confirmed": False},
            ),
            {"rejected": "invalid-input"},
        )
        receipt = (
            self.http.post(batch_path, headers=self.headers, json=body)
            .raise_for_status()
            .json()
        )
        self.assertEqual(receipt["items"][0]["processing_id"], first_id)
        self.assertEqual(
            self.call("batch", "submit_processing_batch", version="3.2", request=body),
            receipt,
        )
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET status='succeeded',result_count=0 WHERE id=%s",
                (first_id,),
            )
        again = (
            self.http.post(
                batch_path + "/preview",
                headers=self.headers,
                json={
                    "mode": "reprocess",
                    "processor": NAME,
                    "raw_data_ids": [self.raw_id],
                },
            )
            .raise_for_status()
            .json()
        )
        confirmed = confirm(again)
        result = self.call(
            "batch", "submit_processing_batch", version="3.2", request=confirmed
        )
        self.assertEqual(
            self.http.post(batch_path, headers=self.headers, json=confirmed)
            .raise_for_status()
            .json(),
            result,
        )
        second_id = result["items"][0]["processing_id"]
        self.assertTrue(second_id and second_id != first_id)
        retained = self.call(
            "history", "read_processing", version="3.2", filter={"ids": [first_id]}
        )
        self.assertEqual([x["id"] for x in retained["items"]], [first_id])
        stats = self.call(
            "history", "processing_stats", version="3.2", filter={"group_by": "status"}
        )
        self.assertEqual(stats["total"], 2)
        self.assertEqual({g["key"] for g in stats["groups"]}, {"queued", "succeeded"})

    def test_parent_completion_stops_transfers_and_disallows_parallel_pipes(
        self,
    ) -> None:
        desc = sample()
        desc["requested_permissions"].append("raw_data.read_content")
        desc["exports"]["download"] = {"permissions": ["raw_data.read_content"]}
        self.connect(None)
        self.connect(desc)
        entry = self.change(self.entry(), True, ["raw_data.read_content"])
        active = asyncio.Event()
        closed = asyncio.Event()

        async def blocked(*_args: object, **_kwargs: object) -> Object:
            active.set()
            try:
                await asyncio.Future[None]()
            finally:
                closed.set()
            return {}

        pending: list[asyncio.Task[Object]] = []

        async def invoke(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            payload = rpc(
                "open_raw_data",
                {
                    "user_context": args["user_context"],
                    "request": {"raw_data_id": self.raw_id, "pipe_id": "test"},
                },
            ) | {"version": "3.2"}
            pending.append(asyncio.create_task(self.gateway.callback(payload)))
            await asyncio.wait_for(active.wait(), 2)
            with self.assertRaises(Rejected) as error:
                await self.gateway.callback(payload)
            self.assertEqual(error.exception.kind, "overloaded")
            return {"status": 200, "body": {}}

        self.transport.side_effect = invoke
        call = AppCall.model_validate(request(entry) | {"method": "download"})
        with patch("src.eupho_core.gateway.calls.transfer", side_effect=blocked):
            self.portal.call(self.gateway.forward, 1, self.token(), call)
        self.assertTrue(closed.is_set())
        self.assertTrue(pending[0].cancelled())
        self.assertFalse(self.gateway.contexts)
