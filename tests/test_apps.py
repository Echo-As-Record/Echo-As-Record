"""应用发现、授权与网关。使用宿主快照、模拟调用和隔离测试库。"""

import asyncio
import base64
import json
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid7

from fastapi.testclient import TestClient
from tenon_sdk import Binding

from src.eupho_core.auth import create_admin
from src.eupho_core.config import AuthConfig
from src.eupho_core.database import Database
from src.eupho_core.gateway.calls import Gateway
from src.eupho_core.gateway.ui import validate_output
from src.eupho_core.http.errors import ApiError
from src.eupho_core.modules.access import Access, admit, change_policy, policy
from src.eupho_core.modules.catalog import AppDirectory
from src.eupho_core.modules.description import parse_app
from src.eupho_core.modules.models import AccessChange, AppCall, Object
from src.eupho_core.processing.capabilities import DescribedProcessor
from src.eupho_core.processing.live_tasks import LiveRun
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.records.models import RecordQuery
from src.eupho_core.records.storage import list_records
from src.eupho_core.role_storage import ensure_role
from src.eupho_core.server import app, create_app
from src.tenon_rpc import Link, Rejected
from tests.fixtures.app.probe import description
from tests.test_auth import CREDENTIALS, LOGIN, LOGOUT, PASSWORD, bearer
from tests.test_live_tasks import process
from tests.test_raw_api import UploadCase

PROBE = Path(__file__).resolve().parent / "fixtures/app/probe.page.json"
NAME = "lab.probe.main"
MODULES = "/api/dev0-2/modules"
GRANTS = "/api/dev0-2/users/me/module-grants"
CALL = "/api/dev0-2/app-calls"
BINDING = Binding("bound", NAME, "2.0", "1.0.0")


def sample() -> Object:
    return description(json.loads(PROBE.read_bytes()))


def provider(name: str = NAME, binding: str = "bound") -> Object:
    return {
        "id": binding,
        "provider": name,
        "version": "2.0",
        "provider_version": "1.0.0",
    }


def view(revision: int, *entries: Object, service: str = "eupho.app") -> Object:
    return {"service": service, "revision": revision, "bindings": list(entries)}


def request(m: Object) -> Object:
    return {
        "app_id": m["id"],
        "app_revision": m["app_revision"],
        "service": "lab.probe",
        "version": "1.0",
        "method": "get",
        "arguments": {"stamp": "2026-12-17"},
    }


def rpc(method: str, args: Object, instance: str = "runtime") -> Object:
    return {
        "caller": {"module": NAME, "instance": instance},
        "service": "eupho.context",
        "version": "3.0",
        "method": method,
        "arguments": args,
    }


def icon() -> bytes:
    def chunk(key: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + key
            + payload
            + struct.pack(">I", zlib.crc32(key + payload))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(4)))
        + chunk(b"IEND", b"")
    )


class AppContractTest(TestCase):
    def test_public_contract(self) -> None:
        schema = app.openapi()
        for path in (
            MODULES,
            GRANTS + "/{module_id}",
            MODULES + "/{module_id}/resources/{app_revision}/{key}",
            GRANTS,
            CALL,
        ):
            for operation in schema["paths"][path].values():
                self.assertTrue(operation["security"])
        self.assertNotIn(MODULES + "/{module_id}/access", schema["paths"])
        self.assertEqual(
            set(schema["paths"][GRANTS + "/{module_id}"]), {"put", "delete"}
        )
        models = schema["components"]["schemas"]
        for name in ("AppModule", "AppGrant"):
            fields = models[name]["properties"]
            self.assertNotIn("availability", fields)
            self.assertNotIn("granted_scope_ids", fields)
            self.assertIn("granted_scopes", fields)
        self.assertIn("granted_scope_ids", models["AccessChange"]["properties"])
        for name in ("AppModule", "AppCall", "Missing"):
            self.assertEqual(
                models[name]["properties"]["app_revision"]["pattern"], "^[0-9a-f]{64}$"
            )
        self.assertIn("permission_request", models["Problem"]["properties"])
        for name in ("AppModule", "AppGrant", "AppCall", "Missing"):
            self.assertFalse(
                {"installation_id", "proof", "binding", "subject"}
                & models[name]["properties"].keys()
            )

    def test_variants_and_nested_control_fields(self) -> None:
        data = sample()
        page = data["pages"]["default"]
        data["pages"]["phone"] = page.copy()
        parsed = parse_app(BINDING, data)
        self.assertEqual(set(parsed.ui), {"default", "phone"})
        data["pages"]["phone"]["id"] = "other"
        with self.assertRaises(ValueError):
            parse_app(BINDING, data)
        body = request({"id": NAME, "app_revision": parsed.revision})
        AppCall.model_validate(body)
        for invalid in (str(uuid7()), "a" * 63, "a" * 65, "A" * 64, "g" * 64, None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                AppCall.model_validate(body | {"app_revision": invalid})
        with self.assertRaises(ValueError):
            AppCall.model_validate(body | {"installation_id": str(uuid7())})
        for key in (
            "user_id",
            "caller",
            "authorization",
            "binding",
            "subject",
            "user_context",
            "proof",
            "__proto__",
            "access_token",
            "task_context",
            "installation_id",
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    AppCall.model_validate(
                        body | {"arguments": {"items": [{key: "forged"}]}}
                    )
                with self.assertRaises(ValueError):
                    validate_output({"items": [{key: "hidden"}]})

    def test_content_revision_depends_on_contract_not_admission_or_key_order(
        self,
    ) -> None:
        data = sample()
        first = parse_app(BINDING, data)
        self.assertRegex(first.revision, r"^[0-9a-f]{64}$")
        reordered = json.loads(json.dumps(data, sort_keys=True))
        replacement = parse_app(Binding("replacement", NAME, "2.0", "1.0.0"), reordered)
        self.assertEqual(first.revision, replacement.revision)
        self.assertNotEqual(first.generation, replacement.generation)
        for binding in (
            Binding("b", "lab.other.main", "2.0", "1.0.0"),
            Binding("b", NAME, "2.0", "1.0.1"),
        ):
            self.assertNotEqual(first.revision, parse_app(binding, data).revision)
        page = data["pages"]["default"]
        export = data["exports"][0]
        changes: list[Object] = [
            {"pages": {"default": page | {"title": "新标题"}}},
            {"pages": {"default": page, "phone": page}},
            {"exports": [export | {"needs": {}}]},
            {"requested_permissions": ["records.read", "model.invoke"]},
            {"icon_base64": base64.b64encode(icon()).decode()},
        ]
        for change in changes:
            with self.subTest(change=change):
                self.assertNotEqual(
                    first.revision, parse_app(BINDING, data | change).revision
                )
        scope = {
            "id": "one",
            "target": "one.invalid",
            "purpose": "test",
            "categories": ["records"],
        }
        data["requested_permissions"].append("data.egress")
        data["egress_scopes"] = [scope]
        scoped = parse_app(BINDING, data)
        for patch_scope in (
            {"target": "two.invalid"},
            {"purpose": "other"},
            {"categories": ["metadata"]},
        ):
            changed = parse_app(
                BINDING, data | {"egress_scopes": [scope | patch_scope]}
            )
            self.assertNotEqual(scoped.revision, changed.revision)

    def test_reject_identity_paths_invalid_icons_permissions_and_routes(self) -> None:
        data = sample()
        export = data["exports"][0]
        for field in data:
            with self.subTest(missing=field), self.assertRaises(ValueError):
                parse_app(BINDING, {k: v for k, v in data.items() if k != field})
        invalid: list[Object] = [
            {"pages": {"default": "../page.json"}},
            {"pages": {}},
            {"requested_permissions": ["unknown"]},
            {"requested_permissions": ["records.read"] * 2},
            {"requested_permissions": []},
            {"requested_permissions": ["records.read", "data.egress"]},
            {"exports": [export | {"version": "2.0"}]},
            {"exports": [export | {"slots": export["slots"] | {"get": "delete"}}]},
            {"exports": [export | {"needs": {"other": {}}}]},
            {"exports": [export | {"needs": {"get": {"scope_ids": ["unknown"]}}}]},
            {"exports": [export, export]},
            {"icon_base64": "!"},
            {"icon_base64": None},
            {"icon_base64": base64.b64encode(icon() + b"extra").decode()},
        ]
        invalid.extend(
            {k: "forged"}
            for k in ("id", "role", "name", "version", "binding", "service", "proof")
        )
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_app(BINDING, data | change)


class DiscoveryTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.link = Link(asyncio.StreamReader())
        self.db = MagicMock(spec=Database)
        self.directory = AppDirectory(self.db, self.link)
        self.admit = self.enterContext(patch("src.eupho_core.modules.catalog.admit"))
        self.call = AsyncMock(return_value=sample())
        self.enterContext(patch.object(self.link, "call", self.call))
        self.job = asyncio.create_task(self.directory.run())

    async def asyncTearDown(self) -> None:
        self.link.stopping.set()
        await asyncio.wait_for(self.job, 2)
        self.assertFalse(self.directory.contains(NAME))

    async def visible(self) -> None:
        async with asyncio.timeout(2):
            while not self.directory.contains(NAME):
                await asyncio.sleep(0.001)

    async def test_no_fallback_or_transient_role_revival(self) -> None:
        self.link.refresh(view(1, provider()))
        await self.visible()
        old = self.admit.call_args.args[1]
        self.call.assert_awaited_once_with(
            "bound", "describe", {}, target=("eupho.app", NAME, "2.0"), timeout_ms=5000
        )
        self.link.refresh(
            view(1, provider(binding="conflict"), service="eupho.collector")
        )
        self.link.refresh(view(2, service="eupho.collector"))
        self.assertFalse(self.directory.contains(NAME))
        await self.visible()
        new = self.admit.call_args.args[1]
        self.assertEqual(new.revision, old.revision)
        self.assertNotEqual(new.generation, old.generation)
        self.assertFalse(self.directory.current(old))
        self.assertTrue(self.directory.current(new))
        self.assertEqual(self.call.await_count, 2)
        self.link.refresh(view(2))
        self.assertFalse(self.directory.contains(NAME))
        self.assertIsNone(self.link.select("eupho.app", NAME, "2.0"))
        self.assertTrue(self.link.changed.is_set())

    async def test_reserved_conflicting_and_incompatible_providers_are_not_probed(
        self,
    ) -> None:
        self.link.refresh(
            view(1, provider("lab.dual.main", "dup"), service="eupho.processor")
        )
        self.link.refresh(
            view(
                1,
                provider(),
                provider("lab.dual.main", "dup-app"),
                provider("lab.old.main", "old") | {"version": "1.0"},
                *(
                    provider(n, n)
                    for n in (
                        "eupho.core.main",
                        "ear.core.main",
                        "ear.audio.ambient",
                        "demo.audio.main",
                        "demo.segments.main",
                        "demo.conversation.main",
                        "ear.daily_report.main",
                        "demo.speech.main",
                    )
                ),
            )
        )
        await self.visible()
        self.assertEqual(self.call.await_count, 1)

    async def test_projection_and_online_and_offline_revisions_are_isolated(
        self,
    ) -> None:
        self.db.instance_id = uuid7()
        self.db.cursor_key = bytes(32)
        saved = Access(True, uuid7(), uuid7(), ("records.read",))
        self.link.refresh(view(1, provider()))
        await self.visible()
        with patch(
            "src.eupho_core.modules.catalog.policies", return_value={NAME: saved}
        ):
            (first,) = await self.directory.available(1)
            first.exports[0].methods.clear()
            (second,) = await self.directory.available(1)
            self.assertTrue(second.exports[0].methods)
            self.assertEqual(first.policy_revision, second.policy_revision)
            (other,) = await self.directory.available(2)
            self.assertEqual(other.app_revision, first.app_revision)
            self.assertNotEqual(other.policy_revision, first.policy_revision)
            self.link.refresh(view(2))
            self.assertEqual(await self.directory.available(1), [])
            (grant,) = await AppDirectory(self.db, None).grants(1)
            self.assertNotEqual(grant.policy_revision, first.policy_revision)
            self.assertEqual(grant.granted_permissions, ["records.read"])

    async def test_readmission_invalidates_delegation_and_inflight_call(
        self,
    ) -> None:
        self.db.instance_id = uuid7()
        self.db.cursor_key = bytes(32)
        saved = Access(True, uuid7(), uuid7(), ("records.read",))
        self.enterContext(
            patch("src.eupho_core.modules.catalog.policy", return_value=saved)
        )
        self.link.refresh(view(1, provider()))
        await self.visible()
        entry = await self.directory.lookup(1, NAME)
        gateway = Gateway(self.db, self.link, self.directory)
        task = str(uuid7())
        call = AppCall.model_validate(
            request(entry.module.model_dump())
            | {
                "method": "defer",
                "arguments": {
                    "stamp": "2026-12-17",
                    "zone": "UTC",
                    "id": None,
                    "base_revision": None,
                    "request_id": task,
                },
            }
        )

        async def answer(
            binding: str, method: str, args: Object, **_kwargs: object
        ) -> Object:
            if method == "describe":
                return sample()
            permit = await gateway.callback(
                rpc(
                    "begin_task",
                    {
                        "user_context": args["user_context"],
                        "task_id": task,
                        "start": "2026-12-17T00:00:00Z",
                        "end": "2026-12-18T00:00:00Z",
                    },
                )
            )
            self.link.refresh(
                view(1, provider(binding="conflict"), service="eupho.collector")
            )
            self.link.refresh(view(2, service="eupho.collector"))
            await self.visible()
            new = await self.directory.lookup(1, NAME)
            self.assertEqual(new.app.binding.id, binding)
            self.assertEqual(new.app.revision, call.app_revision)
            # release_task 无需授权仍有效，但必须属于当前运行代，不能只检查绑定和内容。
            auth = {"user_context": permit["task_context"], "task_id": task}
            with self.assertRaises(Rejected):
                await gateway.callback(rpc("release_task", auth))
            return {"status": 202, "body": {"task_id": task}}

        self.call.side_effect = answer
        self.enterContext(
            patch(
                "src.eupho_core.gateway.calls.current_user",
                return_value=MagicMock(id=1),
            )
        )
        with self.assertRaises(ApiError) as exc:
            await gateway.forward(1, b"test", call)
        self.assertEqual(exc.exception.definition.status, 503)
        self.assertFalse(gateway.contexts)

    async def test_bad_provider_does_not_hide_another_or_retry_on_unrelated_refresh(
        self,
    ) -> None:
        async def answer(binding: str, *_args: object, **_kwargs: object) -> Object:
            return sample() if binding == "bound" else sample() | {"id": NAME}

        self.call.side_effect = answer
        self.link.refresh(view(1, provider("lab.bad.main", "bad"), provider()))
        await self.visible()
        self.assertFalse(self.directory.contains("lab.bad.main"))
        self.link.refresh(view(1, service="eupho.collector"))
        await asyncio.sleep(0)
        self.assertEqual(self.call.await_count, 2)
        self.admit.assert_called_once()

    async def test_late_reply_on_replacement_is_not_admitted(self) -> None:
        entered = asyncio.Event()

        async def answer(binding: str, *_args: object, **_kwargs: object) -> Object:
            if binding == "old":
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    pass
            return sample()

        self.call.side_effect = answer
        self.link.refresh(view(1, provider(binding="old")))
        await asyncio.wait_for(entered.wait(), 2)
        self.link.refresh(view(2, provider()))
        await self.visible()
        self.admit.assert_called_once()
        self.assertEqual(self.admit.call_args.args[1].binding.id, "bound")


class ModuleTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()

        async def make_link() -> Link:
            return Link(asyncio.StreamReader())

        self.link = asyncio.run(make_link())
        self.directory = AppDirectory(self.db, self.link)
        self.gateway = Gateway(self.db, self.link, self.directory)
        self.transport = AsyncMock(return_value=sample())
        self.enterContext(patch.object(self.link, "call", self.transport))
        self.client = self.enterContext(
            TestClient(create_app(self.db, AuthConfig(), self.gateway))
        )
        portal = self.client.portal
        assert portal is not None
        self.portal = portal
        job = portal.start_task_soon(self.directory.run)

        def stop() -> None:
            portal.call(self.link.stopping.set)
            job.result(timeout=5)

        self.addCleanup(stop)
        self.url = f"{MODULES}/{NAME}"
        self.generation = 0
        self.connect(sample())

    def connect(self, data: Object | None) -> None:
        self.generation += 1
        self.transport.return_value = data
        items = [] if data is None else [provider(binding=f"b{self.generation}")]
        self.portal.call(self.link.refresh, view(self.generation, *items))

        async def wait() -> None:
            async with asyncio.timeout(3):
                while self.directory.contains(NAME) != (data is not None):
                    await asyncio.sleep(0.005)

        self.portal.call(wait)

    def entry(self, headers: dict[str, str] | None = None) -> Object:
        (item,) = (
            self.client.get(MODULES, headers=headers or self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        self.assertEqual((item["id"], item["role"]), (NAME, "app"))
        return item

    def grants(self) -> list[Object]:
        return (
            self.client.get(GRANTS, headers=self.headers)
            .raise_for_status()
            .json()["grants"]
        )

    def change(
        self,
        m: Object,
        on: bool,
        permissions: list[str],
        scopes: list[str] | None = None,
        code: int = 200,
    ) -> Object:
        response = self.client.put(
            f"{GRANTS}/{NAME}",
            headers=self.headers,
            json={
                "enabled": on,
                "granted_permissions": permissions,
                "granted_scope_ids": scopes or [],
                "base_policy_revision": m["policy_revision"],
            },
        )
        self.assertEqual(response.status_code, code, response.text[:140])
        return response.json()

    def token(self) -> bytes:
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT token_hash FROM sessions WHERE user_id=1"
            ).fetchone()
            assert row
            return row["token_hash"]

    def test_settings_precede_activation_and_are_frozen_per_call(self) -> None:
        path = f"/api/dev0-2/users/me/module-settings/{NAME}"
        plain = self.entry()
        self.assertNotIn("has_settings", plain)
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 404)
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "compact": {"type": "boolean", "title": "紧凑显示", "default": False}
            },
        }
        configured = sample() | {"settings": schema}
        self.connect(configured)
        shown = self.entry()
        self.assertTrue(shown["has_settings"])
        self.assertNotEqual(shown["app_revision"], plain["app_revision"])
        self.assertNotIn("settings", shown)
        self.assertNotIn("settings_schema", shown)

        def read() -> Object:
            return self.client.get(path, headers=self.headers).raise_for_status().json()

        def save(revision: str, value: bool) -> Object:
            return (
                self.client.put(
                    path,
                    headers=self.headers,
                    json={
                        "base_settings_revision": revision,
                        "settings": {"compact": value},
                    },
                )
                .raise_for_status()
                .json()
            )

        old = read()
        self.assertEqual(old["settings_schema"], schema)
        self.assertEqual(old["settings"], {"compact": False})
        saved = save(old["settings_revision"], True)
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.entry(), shown)
        active = self.change(shown, True, [])
        self.assertTrue(active["has_settings"])
        self.assertNotIn("has_settings", self.grants()[0])
        delivered: list[Object] = []

        async def answer(
            binding: str, method: str, args: Object, **kwargs: object
        ) -> Object:
            self.assertEqual(method, "call")
            delivered.append(args)
            if len(delivered) == 1:
                await asyncio.to_thread(save, saved["settings_revision"], False)
            return {"status": 200, "body": {"ok": True}}

        self.transport.side_effect = answer
        for _ in range(2):
            self.client.post(
                CALL, headers=self.headers, json=request(active)
            ).raise_for_status()
        self.assertEqual(
            [m["settings"] for m in delivered], [{"compact": True}, {"compact": False}]
        )
        self.assertEqual(
            set(delivered[0]),
            {"input", "subject", "service", "version", "method", "settings"},
        )
        self.assertEqual(self.entry(), active)
        self.transport.side_effect = None
        latest = save(read()["settings_revision"], True)
        self.change(active, False, [])
        self.assertEqual(read(), latest)
        self.connect(None)
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 503)
        self.connect(configured)
        self.assertEqual(self.entry()["app_revision"], active["app_revision"])
        self.assertEqual(read()["settings"], {"compact": True})
        self.connect(sample())
        self.assertEqual(self.entry()["app_revision"], plain["app_revision"])
        self.connect(configured)
        self.assertEqual(read()["settings"], {"compact": False})

    def test_policy_lifecycle_and_immutable_resource(self) -> None:
        entry = self.entry()
        self.assertFalse(entry["enabled"])
        self.assertEqual(self.grants(), [])
        self.assertNotIn("availability", entry)
        self.assertNotIn("granted_scope_ids", entry)
        self.assertRegex(entry["app_revision"], r"^[a-f0-9]{64}$")
        path = self.url + f"/resources/{entry['app_revision']}/default"
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 403)
        self.change(entry, False, ["records.read"], code=403)
        self.change(entry, True, ["records.read", "records.read"], code=422)
        self.change(entry, True, ["model.invoke"], code=422)
        active = self.change(entry, True, ["records.read"])
        self.change(entry, True, [], code=409)
        original = self.client.get(path, headers=self.headers).raise_for_status().json()
        self.transport.return_value["pages"]["default"]["calls"].clear()
        self.assertEqual(self.client.get(path, headers=self.headers).json(), original)
        self.assertEqual(
            self.client.get(path + "/extra", headers=self.headers).status_code, 404
        )
        off = self.change(active, False, ["records.read"])
        self.assertEqual(off["granted_permissions"], ["records.read"])
        self.assertEqual(self.grants()[0]["granted_permissions"], ["records.read"])
        self.assertEqual(self.change(off, False, [])["granted_permissions"], [])
        self.assertEqual(self.grants(), [])

    def test_icon_and_explicit_json_boundary(self) -> None:
        self.connect(sample() | {"icon_base64": base64.b64encode(icon()).decode()})
        path = self.url + f"/resources/{self.entry()['app_revision']}/icon"
        res = self.client.get(path, headers=self.headers)
        self.assertEqual(
            (res.status_code, res.headers["content-type"], res.content),
            (200, "image/png", icon()),
        )
        self.assertIn("no-store", res.headers["cache-control"])
        self.assertNotIn("proof", self.client.get(MODULES, headers=self.headers).text)
        payload = json.dumps(request(self.entry())).replace(
            '"method":', '"method":"other", "method":'
        )
        self.assertEqual(
            self.client.post(
                CALL,
                content=payload,
                headers=self.headers | {"content-type": "application/json"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                CALL, content=b"x" * 262145, headers=self.headers
            ).status_code,
            413,
        )

    def test_rebind_offline_revocation_and_private_partition(self) -> None:
        first = self.change(self.entry(), True, ["records.read"])
        subject = policy(self.db, 1, NAME, None).subject
        self.assertIsNotNone(subject)
        self.connect(sample())
        next_entry = self.entry()
        self.assertEqual(first["app_revision"], next_entry["app_revision"])
        self.assertNotEqual(first["policy_revision"], next_entry["policy_revision"])
        self.assertEqual(next_entry["granted_permissions"], ["records.read"])
        self.change(first, True, [], code=409)
        path = self.url + f"/resources/{first['app_revision']}/default"
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 200)
        changed = sample()
        changed["pages"]["default"]["title"] = "更新后的页面"
        self.connect(changed)
        self.assertNotEqual(first["app_revision"], self.entry()["app_revision"])
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 409)
        self.assertEqual(
            self.client.post(
                CALL, headers=self.headers, json=request(first)
            ).status_code,
            409,
        )
        self.connect(None)
        self.assertEqual(
            self.client.get(MODULES, headers=self.headers).json()["modules"], []
        )
        self.assertEqual(
            self.client.post(
                CALL, headers=self.headers, json=request(next_entry)
            ).status_code,
            503,
        )
        (grant,) = self.grants()
        self.assertNotIn("subject", grant)
        for code, form in ((409, next_entry), (204, grant), (404, grant)):
            response = self.client.delete(
                f"{GRANTS}/{NAME}",
                params={"base_policy_revision": form["policy_revision"]},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, code)
        self.assertEqual(self.grants(), [])
        self.connect(sample())
        current = self.entry()
        self.assertFalse(current["enabled"])
        self.assertEqual(current["granted_permissions"], [])
        self.change(current, True, [])
        self.assertEqual(policy(self.db, 1, NAME, None).subject, subject)

    def test_changed_target_never_inherits_grant_even_while_disabled(self) -> None:
        data = sample()
        data["requested_permissions"].append("data.egress")
        scope = {
            "id": "scope",
            "target": "one.invalid",
            "purpose": "test",
            "categories": ["records"],
        }
        data["egress_scopes"] = [scope]
        self.connect(data)
        entry = self.entry()
        self.change(entry, True, ["data.egress"], code=422)
        self.change(entry, True, ["data.egress"], ["other"], code=422)
        active = self.change(entry, True, ["records.read", "data.egress"], ["scope"])
        self.change(active, False, ["records.read", "data.egress"], ["scope"])
        self.assertEqual(self.grants()[0]["granted_scopes"], [scope])
        self.connect(data | {"egress_scopes": [scope | {"target": "two.invalid"}]})
        self.connect(data)
        self.assertEqual(self.entry()["granted_scopes"], [])
        self.assertNotIn("granted_scope_ids", self.grants()[0])
        self.assertEqual(self.entry()["granted_permissions"], ["records.read"])
        self.connect(
            sample()
            | {
                "requested_permissions": [],
                "exports": [sample()["exports"][0] | {"needs": {}}],
            }
        )
        self.connect(data)
        self.assertEqual(self.grants(), [])

    def test_single_policy_winner_and_account_scope(self) -> None:
        first = self.entry()
        payload: Object = {
            "enabled": True,
            "base_policy_revision": first["policy_revision"],
            "granted_permissions": [],
        }
        create_admin(self.db, "owner", PASSWORD)
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "owner"}).json()[
                "access_token"
            ]
        )
        self.assertEqual(
            self.client.put(
                f"{GRANTS}/{NAME}", headers=other, json=payload
            ).status_code,
            409,
        )

        def change(_: int) -> int:
            return self.client.put(
                f"{GRANTS}/{NAME}", headers=self.headers, json=payload
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(change, range(2))), [200, 409])
        self.assertFalse(self.entry(other)["enabled"])

    def test_app_cannot_take_over_processor_or_commit_stale_approval(self) -> None:
        with self.db.connect() as conn:
            ensure_role(conn, "lab.measure.main", "processor")
        with self.assertRaises(ValueError):
            admit(
                self.db,
                parse_app(Binding("b", "lab.measure.main", "2.0", "1.0.0"), sample()),
                lambda: True,
            )
        entry = self.portal.call(self.directory.lookup, 1, NAME)
        change = AccessChange(
            enabled=True,
            granted_permissions=["records.read"],
            base_policy_revision=entry.module.policy_revision,
        )
        passes = iter([True, False])
        with self.assertRaises(ApiError):
            change_policy(
                self.db,
                1,
                NAME,
                change.base_policy_revision,
                entry.app,
                change,
                lambda: next(passes),
            )
        self.assertEqual(self.grants(), [])
        self.assertEqual(self.entry()["policy_revision"], entry.module.policy_revision)

    def test_combined_directory_has_only_one_processor_policy(self) -> None:
        # 同一目录里的处理器只能走输入批准，不得误入应用授权或共享分区。
        self.put(self.data).raise_for_status()
        proc = process("lab.meter.main")
        name = proc.binding.provider
        with self.db.connect() as conn:
            ensure_role(conn, name, "processor")
        run = LiveRun.start(proc, lambda: True)

        def lookup(key: str) -> tuple[DescribedProcessor, LiveRun] | None:
            return (proc, run) if key == name else None

        runtime = MagicMock(spec=ProcessorRuntime)
        runtime.snapshot.return_value = {name: proc}
        runtime.lookup.side_effect = lookup
        with TestClient(
            create_app(self.db, AuthConfig(), self.gateway, runtime)
        ) as client:
            items = (
                client.get(MODULES, headers=self.headers)
                .raise_for_status()
                .json()["modules"]
            )
            self.assertEqual([m["id"] for m in items], sorted([NAME, name]))
            before = next(m for m in items if m["id"] == name)
            url = f"{GRANTS}/{name}"
            approve = {
                "base_policy_revision": before["policy_revision"],
                "confirm_inputs": True,
            }
            granted = (
                client.put(url, headers=self.headers, json=approve)
                .raise_for_status()
                .json()
            )
            self.assertEqual(granted["role"], "processor")
            endpoint = "/api/dev0-2/processing"
            source = {"raw_data_id": str(self.data["id"]), "processor": name}
            body = {
                **source,
                "request_id": str(uuid7()),
                "policy_revision": granted["policy_revision"],
                "retry_processing_id": None,
            }
            job = (
                client.post(endpoint, headers=self.headers, json=body)
                .raise_for_status()
                .json()
            )
            self.assertEqual(job["status"], "queued")
            (mine,) = (
                client.get(GRANTS, headers=self.headers)
                .raise_for_status()
                .json()["grants"]
            )
            self.assertEqual(mine["id"], name)
            client.delete(
                f"{GRANTS}/{name}",
                headers=self.headers,
                params={"base_policy_revision": mine["policy_revision"]},
            ).raise_for_status()
            latest = (
                client.get(endpoint, headers=self.headers, params=source | {"limit": 1})
                .raise_for_status()
                .json()["items"][0]
            )
            self.assertEqual((latest["id"], latest["status"]), (job["id"], "cancelled"))
            self.assertEqual(
                client.post(endpoint, headers=self.headers, json=body).status_code, 403
            )
            self.assertEqual(
                client.put(url, headers=self.headers, json=approve).status_code, 409
            )
            self.assertFalse(policy(self.db, 1, name, None).retained())

    def test_save_is_delivered_once_even_if_disabled_after_admission(self) -> None:
        # 即使此账号已批准读取记录，本方法未请求读取，不能发放额外资格。
        entry = self.change(self.entry(), True, ["records.read"])
        marker = str(uuid7())
        save = request(entry) | {"method": "mark", "arguments": {"request_id": marker}}
        committed: dict[str, str] = {}

        async def invoke(
            binding: str, method: str, params: Object, *, target: tuple[str, str, str]
        ) -> Object:
            self.assertEqual(
                (binding, method, target), ("b1", "call", ("eupho.app", NAME, "2.0"))
            )
            self.assertEqual(
                set(params), {"subject", "service", "version", "method", "input"}
            )
            self.assertFalse(self.gateway.contexts)
            self.assertEqual(self.gateway.in_flight, 1)
            subject = params["subject"]
            if params["method"] == "mark":
                self.assertEqual(params["input"], save["arguments"])
                self.assertNotIn(subject, committed)
                committed[subject] = params["input"]["request_id"]
                await asyncio.to_thread(self.change, entry, False, [])
            return {"status": 200, "body": {"marker": committed[subject]}}

        self.transport.reset_mock()
        self.transport.side_effect = invoke
        with patch.object(
            self.directory, "lookup", wraps=self.directory.lookup
        ) as lookup:
            response = self.client.post(CALL, headers=self.headers, json=save)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"marker": marker})
            self.assertEqual(lookup.await_count, 1)
        self.assertEqual(self.gateway.in_flight, 0)
        self.assertEqual(
            self.client.post(CALL, headers=self.headers, json=save).status_code, 403
        )
        self.assertEqual(self.transport.await_count, 1)
        current = self.change(self.entry(), True, [])
        self.assertEqual(
            self.client.post(CALL, headers=self.headers, json=request(current)).json(),
            {"marker": marker},
        )

    def test_session_must_still_belong_to_recipient_on_return(self) -> None:
        entry = self.change(self.entry(), True, [])

        async def invoke(*_args: object, **_kwargs: object) -> Object:
            response = await asyncio.to_thread(
                self.client.post, LOGOUT, headers=self.headers
            )
            self.assertEqual(response.status_code, 204)
            return {"status": 200, "body": {"private": "do-not-return"}}

        self.transport.side_effect = invoke
        response = self.client.post(CALL, headers=self.headers, json=request(entry))
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("do-not-return", response.text)
        self.assertFalse(self.gateway.contexts)
        self.assertEqual(self.gateway.in_flight, 0)

    def test_first_protected_read_pins_instance_and_each_new_read_checks_policy(
        self,
    ) -> None:
        entry = self.change(self.entry(), True, ["records.read"])
        self.put(self.data).raise_for_status()
        call = AppCall.model_validate(
            request(entry) | {"method": "scan", "arguments": Object()}
        )
        seen: Object = {}

        async def invoke(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            self.assertEqual(
                set(args),
                {"subject", "service", "version", "method", "input", "user_context"},
            )
            self.assertEqual(
                (args["service"], args["version"], args["method"]),
                ("lab.probe", "1.0", "scan"),
            )
            handle = args["user_context"]
            auth = {"user_context": handle}
            seen.update(rpc("read_records", auth | {"filter": {}}))
            ctx = self.gateway.contexts[handle]
            self.assertIsNone(ctx.instance)
            invalid: list[Object] = [
                {"version": "2.0"},
                {"caller": {"module": "lab.other.main", "instance": "other"}},
                {"caller": {"module": NAME, "instance": ""}},
                {"arguments": auth | {"user_id": 1, "filter": {}}},
                {"arguments": {"user_context": [], "filter": {}}},
                {"method": "resolve", "arguments": auth},
            ]
            for change in invalid:
                with self.assertRaises(Rejected):
                    await self.gateway.callback(seen | change)
            self.assertIsNone(ctx.instance)
            (row,) = (await self.gateway.callback(seen))["items"]
            self.assertEqual(row["raw_data_id"], self.data["id"])
            self.assertNotIn("user_id", row)
            self.assertEqual(ctx.instance, "runtime")
            with self.assertRaises(Rejected):
                await self.gateway.callback(
                    rpc("read_records", seen["arguments"], "other")
                )
            with self.assertRaises(Rejected):
                await self.gateway.callback(
                    rpc(
                        "begin_task",
                        auth
                        | {
                            "task_id": str(uuid7()),
                            "start": "2026-12-17T00:00:00Z",
                            "end": "2026-12-18T00:00:00Z",
                        },
                    )
                )
            ctx.deadline = time.monotonic() - 1
            with self.assertRaises(Rejected):
                await self.gateway.callback(seen)
            ctx.deadline = time.monotonic() + 5

            def read_and_revoke(db: Database, user: int, query: RecordQuery):
                rows = list_records(db, user, query)
                self.change(entry, True, [])
                return rows

            # 已经准入的读取仍返回；下一次访问需要重新获准。
            with patch(
                "src.eupho_core.gateway.calls.list_records", side_effect=read_and_revoke
            ):
                self.assertEqual((await self.gateway.callback(seen))["items"], [row])
            with self.assertRaises(Rejected):
                await self.gateway.callback(seen)
            return {"status": 200, "body": {"count": 1}}

        self.transport.side_effect = invoke
        self.assertEqual(
            self.portal.call(self.gateway.forward, 1, self.token(), call),
            (200, {"count": 1}),
        )
        self.assertFalse(self.gateway.contexts)
        with self.assertRaises(Rejected):
            self.portal.call(self.gateway.callback, seen)

    def test_logout_during_record_read_blocks_both_deliveries(self) -> None:
        entry = self.change(self.entry(), True, ["records.read"])
        self.put(self.data).raise_for_status()

        def read_and_logout(db: Database, user: int, query: RecordQuery):
            records = list_records(db, user, query)
            self.assertEqual(len(records.items), 1)
            self.client.post(LOGOUT, headers=self.headers).raise_for_status()
            return records

        async def invoke(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            read = rpc(
                "read_records", {"user_context": args["user_context"], "filter": {}}
            )
            with self.assertRaises(Rejected):
                await self.gateway.callback(read)
            return {"status": 200, "body": {"private": "hidden"}}

        self.transport.side_effect = invoke
        with patch(
            "src.eupho_core.gateway.calls.list_records", side_effect=read_and_logout
        ) as read:
            reply = self.client.post(
                CALL,
                headers=self.headers,
                json=request(entry) | {"method": "scan", "arguments": Object()},
            )
            read.assert_called_once()
        self.assertEqual(reply.status_code, 401)
        self.assertNotIn("hidden", reply.text)
        self.assertFalse(self.gateway.contexts)

    def test_leaked_handle_or_subject_rejected_and_slots_released(self) -> None:
        entry = self.change(self.entry(), True, ["records.read"])
        for field in ("subject", "user_context"):

            async def leak(
                _binding: str,
                _method: str,
                args: Object,
                key: str = field,
                **_kwargs: object,
            ) -> Object:
                return {"status": 200, "body": {"text": args[key]}}

            self.transport.side_effect = leak
            response = self.client.post(
                CALL,
                headers=self.headers,
                json=request(entry) | {"method": "scan", "arguments": Object()},
            )
            self.assertEqual(response.status_code, 502)
            self.assertFalse(self.gateway.contexts)
            self.assertEqual(self.gateway.in_flight, 0)

    def test_plain_calls_share_capacity_without_creating_handles(self) -> None:
        entry = self.change(self.entry(), True, [])
        self.gateway.in_flight = 32
        self.transport.reset_mock()
        response = self.client.post(CALL, headers=self.headers, json=request(entry))
        self.assertEqual(response.status_code, 429)
        self.transport.assert_not_called()
        self.assertFalse(self.gateway.contexts)

    def test_transient_role_conflict_cannot_revive_an_inflight_handle(self) -> None:
        entry = self.change(self.entry(), True, ["records.read"])

        async def callback(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            if _method == "describe":
                return sample()
            self.link.refresh(
                view(1, provider(binding="processor"), service="eupho.processor")
            )
            self.link.refresh(view(2, service="eupho.processor"))
            async with asyncio.timeout(3):
                while not self.directory.contains(NAME):
                    await asyncio.sleep(0.005)
            current = await self.directory.lookup(1, NAME)
            self.assertEqual(current.app.binding.id, _binding)
            self.assertEqual(current.app.revision, entry["app_revision"])
            self.assertNotEqual(
                current.module.policy_revision, entry["policy_revision"]
            )
            with self.assertRaises(Rejected):
                await self.gateway.callback(
                    rpc(
                        "read_records",
                        {"user_context": args["user_context"], "filter": {}},
                    )
                )
            return {"status": 200, "body": {}}

        self.transport.side_effect = callback
        self.assertEqual(
            self.client.post(
                CALL,
                headers=self.headers,
                json=request(entry) | {"method": "scan", "arguments": Object()},
            ).status_code,
            503,
        )

    def test_single_registration_scope_runtime_and_final_admission(self) -> None:
        entry = self.change(self.entry(), True, ["records.read"])
        self.put(self.data).raise_for_status()
        window = {"start": "2026-12-16T16:00:00Z", "end": "2026-12-17T16:00:00Z"}
        gateway = self.gateway

        async def invoke(
            binding: str, method: str, params: Object, *, target: tuple[str, str, str]
        ) -> Object:
            task = params["input"]["request_id"]
            start = (
                {"user_context": params["user_context"]} | window | {"task_id": task}
            )
            with self.assertRaises(Rejected):
                await gateway.callback(
                    rpc("begin_task", start | {"start": "2026-12-17T00:00:00Z"})
                )
            results = await asyncio.gather(
                *(gateway.callback(rpc("begin_task", start)) for _ in range(2)),
                return_exceptions=True,
            )
            self.assertEqual(sum(isinstance(r, dict) for r in results), 1)
            self.assertEqual(sum(isinstance(r, Rejected) for r in results), 1)
            with self.assertRaises(Rejected):
                await gateway.callback(rpc("begin_task", start))
            return {"status": 202, "body": {"task_id": task}}

        self.transport.side_effect = invoke

        def begin() -> Object:
            task = str(uuid7())
            call = request(entry) | {
                "method": "defer",
                "arguments": {
                    "stamp": "2026-12-17",
                    "zone": "Asia/Shanghai",
                    "id": None,
                    "base_revision": None,
                    "request_id": task,
                },
            }
            response = self.client.post(CALL, json=call, headers=self.headers)
            self.assertEqual(
                (response.status_code, response.json()), (202, {"task_id": task})
            )
            self.assertFalse(gateway.contexts)
            (permit,) = gateway.permits
            return {"user_context": permit, "task_id": task}

        async def finish(auth: Object) -> None:
            for fields in (
                {"start": window["end"]},
                {"user_id": 2},
                {"time_match": "ends_in"},
            ):
                with self.assertRaises(Rejected):
                    await gateway.callback(
                        rpc("read_records", auth | {"filter": window | fields})
                    )
            with self.assertRaises(Rejected):
                await gateway.callback(rpc("end_task", auth, "other"))
            with self.assertRaises(Rejected):
                await gateway.callback(
                    rpc("end_task", auth | {"task_id": str(uuid7())})
                )
            (row,) = (
                await gateway.callback(rpc("read_records", auth | {"filter": window}))
            )["items"]
            self.assertEqual(row["raw_data_id"], self.data["id"])
            self.assertNotIn("user_id", row)
            self.assertEqual(
                await gateway.callback(rpc("end_task", auth)), {"accepted": True}
            )
            with self.assertRaises(Rejected):
                await gateway.callback(rpc("end_task", auth))

        self.portal.call(finish, begin())
        auth = begin()
        self.change(entry, True, [])
        for method, args in (
            ("read_records", auth | {"filter": window}),
            ("end_task", auth),
        ):
            with self.assertRaises(Rejected):
                self.portal.call(gateway.callback, rpc(method, args))
        self.assertEqual(
            self.portal.call(gateway.callback, rpc("release_task", auth)), {}
        )
        self.assertFalse(gateway.permits)

        self.change(self.entry(), True, ["records.read"])
        delegated = begin()

        def read_and_logout(db: Database, user: int, query: RecordQuery):
            rows = list_records(db, user, query)
            self.client.post(LOGOUT, headers=self.headers).raise_for_status()
            return rows

        with patch(
            "src.eupho_core.gateway.calls.list_records", side_effect=read_and_logout
        ) as read:
            with self.assertRaises(Rejected):
                self.portal.call(
                    gateway.callback,
                    rpc("read_records", delegated | {"filter": window}),
                )
            read.assert_called_once()
        self.assertEqual(
            self.portal.call(gateway.callback, rpc("release_task", delegated)), {}
        )
