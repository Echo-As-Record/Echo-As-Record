"""受信交付、授权和绑定边界。账号、清单和业务输入全部合成。"""

import asyncio
import json
import shutil
import struct
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid7

from fastapi.testclient import TestClient
from pydantic import ValidationError

from modules.daily_report.store import Reports, signature
from src.ear_core.auth import create_admin
from src.ear_core.config import AuthConfig
from src.ear_core.gateway.calls import Context, Gateway
from src.ear_core.gateway.ui import validate_output, validate_pages
from src.ear_core.http.errors import ApiError
from src.ear_core.modules.catalog import lookup
from src.ear_core.modules.installation import (
    inspect_package,
    publish,
    requirements,
    stage,
    withdraw,
)
from src.ear_core.modules.models import AppCall, Needs, Object
from src.ear_core.server import app, create_app
from src.tenon_rpc import Link, Rejected
from tests.test_auth import CREDENTIALS, LOGIN, PASSWORD, bearer
from tests.test_raw_api import UploadCase

REPORT = Path(__file__).resolve().parents[1] / "modules/daily_report"
MODULES = "/api/dev0-1/modules"
CALL = "/api/dev0-1/app-calls"


def prepare(folder: Path, *, extra: str = "") -> Path:
    src = folder / "src"
    shutil.copytree(
        REPORT,
        src,
        ignore=shutil.ignore_patterns("*.py", "__pycache__"),
    )
    if extra:
        p = src / "package.toml"
        p.write_text(p.read_text().replace('permissions = ["records.read"]', extra, 1))
    target = folder / "stage"
    stage(src, target)
    return target


def request(m: Object) -> Object:
    return {
        "app_id": m["id"],
        "installation_id": m["installation_id"],
        "app_revision": m["app_revision"],
        "service": "ear.reports",
        "version": "1.0",
        "method": "get",
        "arguments": {"date": "2026-12-21"},
    }


class AppContractTest(TestCase):
    def test_public_contract(self) -> None:
        schema = app.openapi()
        for path in (
            MODULES,
            MODULES + "/{installation_id}",
            MODULES + "/{installation_id}/access",
            MODULES + "/{installation_id}/resources/{app_revision}/{key}",
            CALL,
        ):
            for operation in schema["paths"][path].values():
                self.assertTrue(operation["security"])
        self.assertIn(
            "permission_request",
            schema["components"]["schemas"]["Problem"]["properties"],
        )
        self.assertNotIn("proof", str(schema["components"]["schemas"]["Module"]))

    def test_variant_and_hidden_identity(self) -> None:
        delivery = inspect_package(REPORT)
        exports = [e.model_dump() for e in delivery.definition.exports or []]
        page = delivery.pages["default"]
        validate_pages({"default": page, "phone": page}, exports)
        with self.assertRaises(ValueError):
            validate_pages({"default": page, "phone": page | {"id": "other"}}, exports)
        body = request(
            {
                "id": "ear.daily_report.main",
                "installation_id": str(uuid7()),
                "app_revision": str(uuid7()),
            }
        )
        for key in (
            "user_id",
            "caller",
            "authorization",
            "binding",
            "subject",
            "user_context",
            "proof",
            "__proto__",
        ):
            with self.subTest(key=key), self.assertRaises(ValidationError):
                AppCall.model_validate(
                    body | {"arguments": {"items": [{key: "forged"}]}}
                )

    def test_reserved_output_fields_are_not_forwarded(self) -> None:
        for key in ("user_context", "proof", "subject", "access_token", "caller"):
            with self.assertRaises(ValueError):
                validate_output({"items": [{key: "hidden"}]})

    def test_reject_unsafe_manifest_and_resources(self) -> None:
        with TemporaryDirectory() as d:
            src = Path(d) / "src"
            shutil.copytree(
                REPORT, src, ignore=shutil.ignore_patterns("*.py", "__pycache__")
            )
            path = src / "package.toml"
            manifest = path.read_text()
            for change in (
                manifest.replace(
                    'default = "report.page.json"', 'default = "../page.json"'
                ),
                manifest.replace('"records.read"', '"unknown"'),
                manifest.replace('"ear.reports" = ["1.0"]', '"ear.reports" = ["2.0"]'),
                manifest.replace('get = "load"', 'get = "delete"'),
                manifest.replace('role = "app"', 'role = "processor"'),
                manifest.replace("optional = false", "optional = true"),
            ):
                path.write_text(change)
                with self.assertRaises(ValueError):
                    inspect_package(src)
            path.write_text(manifest.replace("report.page.json", "linked.json"))
            (src / "linked.json").symlink_to(src / "report.page.json")
            with self.assertRaises(ValueError):
                stage(src, Path(d) / "out")

    def test_service_selection_does_not_fall_back(self) -> None:
        async def scenario() -> None:
            link = Link(
                asyncio.StreamReader(), "demo.processor", "demo.conversation.main"
            )
            link.refresh(
                {
                    "service": "ear.reports",
                    "revision": 1,
                    "bindings": [
                        {"id": "other", "provider": "ear.other.main", "version": "1.9"},
                        {
                            "id": "right",
                            "provider": "ear.daily_report.main",
                            "version": "1.1",
                        },
                    ],
                }
            )
            self.assertEqual(
                link.select("ear.reports", "ear.daily_report.main", "1.0"), "right"
            )
            self.assertIsNone(
                link.select("ear.reports", "ear.daily_report.main", "1.2")
            )
            self.assertIsNone(
                link.select("ear.reports", "ear.daily_report.main", "2.0")
            )
            link.refresh(
                {
                    "service": "ear.reports",
                    "revision": 2,
                    "bindings": [
                        {"id": "other", "provider": "ear.other.main", "version": "1.9"}
                    ],
                }
            )
            self.assertIsNone(
                link.select("ear.reports", "ear.daily_report.main", "1.0")
            )
            with self.assertRaises(Rejected):
                await link.call(
                    "right",
                    "get",
                    {},
                    target=("ear.reports", "ear.daily_report.main", "1.0"),
                )

        asyncio.run(scenario())


class ModuleTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.package = prepare(self.base)
        self.install, self.revision = publish(self.db, self.package)
        self.url = f"{MODULES}/{self.install}"

    def entry(self) -> Object:
        return self.client.get(self.url, headers=self.headers).raise_for_status().json()

    def change(
        self,
        m: Object,
        on: bool,
        permissions: list[str],
        scopes: list[str] | None = None,
        code: int = 200,
    ) -> Object:
        response = self.client.put(
            self.url + "/access",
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

    def test_policy_lifecycle_and_immutable_resource(self) -> None:
        entry = self.entry()
        self.assertFalse(entry["enabled"])
        self.assertEqual(entry["availability"], "unavailable")
        path = self.url + f"/resources/{self.revision}/default"
        self.assertEqual(self.client.get(path, headers=self.headers).status_code, 403)
        self.change(entry, False, ["records.read"], code=403)
        self.change(entry, True, ["records.read", "records.read"], code=422)
        self.change(entry, True, ["model.invoke"], code=422)
        active = self.change(entry, True, ["records.read"])
        self.change(entry, True, [], code=409)
        original = self.client.get(path, headers=self.headers).raise_for_status().json()
        (self.package / "report.page.json").write_text("{}")
        self.assertEqual(self.client.get(path, headers=self.headers).json(), original)
        self.assertEqual(
            self.client.get(path + "/extra", headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.client.post(
                CALL, headers=self.headers, json=request(active)
            ).status_code,
            503,
        )
        off = self.change(active, False, ["records.read"])
        self.assertEqual(off["granted_permissions"], ["records.read"])
        self.assertEqual(self.change(off, False, [])["granted_permissions"], [])

    def test_icon_and_explicit_json_boundary(self) -> None:
        def chunk(key: bytes, payload: bytes) -> bytes:
            return (
                struct.pack(">I", len(payload))
                + key
                + payload
                + struct.pack(">I", zlib.crc32(key + payload))
            )

        data = (
            b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(4)))
            + chunk(b"IEND", b"")
        )
        source = self.base / "icon-source"
        shutil.copytree(
            REPORT, source, ignore=shutil.ignore_patterns("*.py", "__pycache__")
        )
        path = source / "package.toml"
        path.write_text(
            path.read_text().replace(
                "[modules.extensions.ear.app.ui]",
                '[modules.extensions.ear.app]\nicon="test.png"\n[modules.extensions.ear.app.ui]',
            )
        )
        (source / "test.png").write_bytes(data)
        dest = self.base / "icons"
        stage(source, dest)
        _, rev = publish(self.db, dest, self.revision)
        res = self.client.get(self.url + f"/resources/{rev}/icon", headers=self.headers)
        self.assertEqual(
            (res.status_code, res.headers["content-type"], res.content),
            (200, "image/png", data),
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
        (source / "test.png").write_bytes(data + b"extra")
        with self.assertRaises(ValueError):
            inspect_package(source)

    def test_upgrade_reinstall_and_stale_settings(self) -> None:
        current = self.change(self.entry(), True, ["records.read"])
        subject = lookup(self.db, 1, self.install).subject
        updated = prepare(self.base / "upgrade")
        with self.assertRaises(ValueError):
            publish(self.db, updated, uuid7())
        key, rev = publish(self.db, updated, self.revision)
        self.assertEqual(key, self.install)
        self.assertNotEqual(rev, self.revision)
        self.assertEqual(lookup(self.db, 1, key).subject, subject)
        self.assertEqual(self.entry()["granted_permissions"], ["records.read"])
        self.change(current, True, [], code=409)
        self.assertEqual(
            self.client.get(
                self.url + f"/resources/{self.revision}/default", headers=self.headers
            ).status_code,
            409,
        )
        with self.assertRaises(ValueError):
            withdraw(self.db, key, self.revision)
        withdraw(self.db, key, rev)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).status_code, 404
        )
        self.assertEqual(requirements(self.db), "additional_requires = []\n")
        with self.assertRaises(ValueError):
            publish(self.db, updated)
        key2, _ = publish(self.db, prepare(self.base / "again"))
        self.assertNotEqual(key2, key)
        self.assertFalse(lookup(self.db, 1, key2).enabled)
        self.assertEqual(lookup(self.db, 1, key2).permissions, [])

    def test_changed_target_never_inherits_grant(self) -> None:
        fields = 'permissions=["records.read","data.egress"]\negress_scopes=[{id="scope",target="one.invalid",purpose="test",categories=["records"]}]'
        _, rev = publish(
            self.db, prepare(self.base / "extra", extra=fields), self.revision
        )
        entry = self.entry()
        self.change(entry, True, ["data.egress"], code=422)
        self.change(entry, True, ["data.egress"], ["other"], code=422)
        self.change(entry, True, ["records.read", "data.egress"], ["scope"])
        publish(
            self.db,
            prepare(
                self.base / "changed",
                extra=fields.replace("one.invalid", "two.invalid"),
            ),
            rev,
        )
        self.assertEqual(self.entry()["granted_scope_ids"], [])
        self.assertEqual(self.entry()["granted_permissions"], ["records.read"])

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
                self.url + "/access", headers=other, json=payload
            ).status_code,
            409,
        )

        def change(_: int) -> int:
            return self.client.put(
                self.url + "/access", headers=self.headers, json=payload
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(change, range(2))), [200, 409])
        self.assertFalse(self.client.get(self.url, headers=other).json()["enabled"])

    def test_reject_staged_package_change_and_major_conflict(self) -> None:
        folder = prepare(self.base / "new")
        (folder / "extra").write_text("unexpected")
        with self.assertRaises(ValueError):
            publish(self.db, folder, self.revision)
        src = self.base / "conflict"
        shutil.copytree(
            REPORT, src, ignore=shutil.ignore_patterns("*.py", "__pycache__")
        )
        for file in src.iterdir():
            file.write_text(
                file.read_text()
                .replace("daily_report", "other")
                .replace('"1.0"', '"2.0"')
                .replace('protocol = "2.0"', 'protocol = "1.0"')
                .replace(
                    'service = "ear.context"\nversion = "2.0"',
                    'service = "ear.context"\nversion = "1.0"',
                )
            )
        target = self.base / "second"
        stage(src, target)
        with self.assertRaisesRegex(ValueError, "conflicting service majors"):
            publish(self.db, target)
        self.assertEqual(requirements(self.db).count("ear.reports"), 1)

    def test_app_cannot_take_over_retired_processor_installation(self) -> None:
        old_revision = uuid7()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
                VALUES('demo.segments.main',%s,%s,
                '{"id":"demo.segments.main","role":"processor","name":"旧模块","version":"0.1.0"}','{}')""",
                (uuid7(), old_revision),
            )
        source = self.base / "src"
        manifest = source / "package.toml"
        manifest.write_text(
            manifest.read_text()
            .replace('namespace = "ear"', 'namespace = "demo"')
            .replace('id = "daily_report"', 'id = "segments"')
        )
        staged = self.base / "other"
        stage(source, staged)
        with self.assertRaisesRegex(ValueError, "non-app installation"):
            publish(self.db, staged, old_revision)

    def test_existing_processor_has_only_one_policy(self) -> None:
        entries = self.client.get(MODULES, headers=self.headers).json()["modules"]
        proc = next(m for m in entries if m["role"] == "processor")
        self.url = MODULES + "/" + proc["installation_id"]
        current = self.change(proc, True, [])
        legacy = "/api/dev0-1/processors/demo.conversation.main/access"
        old = self.client.get(legacy, headers=self.headers).json()
        self.assertTrue(old["enabled"])
        self.client.put(
            legacy, headers=self.headers, json=old | {"enabled": False}
        ).raise_for_status()
        self.assertFalse(self.entry()["enabled"])
        self.change(current, True, [], code=409)

    def test_policy_conflict_after_committed_save_requires_readback(self) -> None:
        # 只替换 Tenon 传输。让另一个客户端在日报落库之后、网关复核之前撤回读取记录权限。
        entry = self.change(self.entry(), True, ["records.read"])
        read = request(entry)
        args: Object = {
            "date": read["arguments"]["date"],
            "id": str(uuid7()),
            "base_revision": None,
            "request_id": str(uuid7()),
            "items": [{"id": str(uuid7()), "title": "合成样例", "content": "已保存"}],
        }
        save = read | {"method": "save", "arguments": args}
        proof = json.loads((self.package / "ear-delivery.json").read_bytes())["proof"]
        page = json.loads((self.package / "report.page.json").read_bytes())
        link = MagicMock(spec=Link)
        link.select.return_value = "bound"
        gateway = Gateway(self.db, link)
        committed: list[Object] = []

        async def invoke(
            binding: str, method: str, params: Object, *, target: tuple[str, str, str]
        ) -> Object:
            resolved = await gateway.resolve(
                {
                    "service": "ear.context",
                    "version": "1.0",
                    "method": "resolve",
                    "arguments": params | {"proof": proof},
                    "caller": {"module": entry["id"], "instance": "test-instance"},
                }
            )
            subject, data = resolved["subject"], resolved["input"]
            store = Reports(self.base / "report.sqlite3", page)
            try:
                if method == "get":
                    return {"status": 200, "body": store.get(subject, data["date"])}
                self.assertEqual(method, "save")
                body = store.save(
                    subject, method, data, signature(method, data), data["items"]
                )
                if not committed:
                    self.change(entry, True, [])
                committed.append(body)
                return {"status": 200, "body": body}
            finally:
                store.db.close()

        link.call = AsyncMock(side_effect=invoke)
        with TestClient(create_app(self.db, AuthConfig(), gateway)) as client:
            conflict = client.post(CALL, headers=self.headers, json=save)
            self.assertEqual(conflict.status_code, 409)
            self.assertTrue(conflict.json()["type"].endswith("/policy-conflict"))
            self.assertNotIn("permission_request", conflict.json())
            self.assertNotIn("已保存", conflict.text)
            self.assertEqual(len(committed), 1)
            current = self.entry()
            self.assertTrue(current["enabled"])
            self.assertEqual(current["granted_permissions"], [])
            state = (
                client.post(CALL, headers=self.headers, json=request(current))
                .raise_for_status()
                .json()
            )
            self.assertEqual(state["report"], committed[0])
            self.assertEqual(state["report"]["items"], args["items"])
            # 按日报自身的回执约定显式重放，不能创建新修订。
            replay = (
                client.post(CALL, headers=self.headers, json=save)
                .raise_for_status()
                .json()
            )
            self.assertEqual(replay, state["report"])
            self.assertEqual(self.entry()["granted_permissions"], [])

    def test_cannot_resolve_wrong_module_proof_or_expired_context(self) -> None:
        entry = self.change(self.entry(), True, [])
        call = AppCall.model_validate(request(entry))
        proof = json.loads((self.package / "ear-delivery.json").read_text())["proof"]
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
                        {"id": "b", "version": "1.0", "provider": call.app_id}
                    ],
                }
            )
            gateway = Gateway(self.db, link)
            seen: Object = {}

            async def callback(
                binding: str, method: str, args: Object, *, target: tuple[str, str, str]
            ) -> Object:
                self.assertEqual(set(args), {"user_context"})
                seen.update(
                    {
                        "service": "ear.context",
                        "version": "1.0",
                        "method": "resolve",
                        "arguments": args | {"proof": proof},
                        "caller": {"module": call.app_id, "instance": "runtime-a"},
                    }
                )
                for change in (
                    {"arguments": args | {"proof": "other"}},
                    {"caller": {"module": "another.app.main", "instance": "runtime-b"}},
                ):
                    with self.assertRaises(Rejected):
                        await gateway.resolve(seen | change)
                resolved = await gateway.resolve(seen)
                self.assertEqual(resolved["input"], call.arguments)
                self.assertNotIn("user_id", resolved)
                with self.assertRaises(Rejected):
                    await gateway.resolve(seen)
                with self.assertRaises(Rejected):
                    await gateway.resolve(
                        seen
                        | {"method": "read_records", "arguments": args | {"filter": {}}}
                    )
                self.change(entry, False, [])
                return {"status": 200, "body": {}}

            with (
                patch.object(link, "call", new=AsyncMock(side_effect=callback)),
                self.assertRaises(ApiError) as exc,
            ):
                await gateway.forward(1, token, call)
            self.assertEqual(exc.exception.definition.status, 403)
            self.assertFalse(gateway.contexts)
            with self.assertRaises(Rejected):
                await gateway.resolve(seen)

        asyncio.run(scenario())

    def test_protected_read_rechecks_session_lifetime_and_runtime(self) -> None:
        entry = self.change(self.entry(), True, ["records.read"])
        call = AppCall.model_validate(
            request(entry)
            | {"method": "generate", "arguments": {"request_id": str(uuid7())}}
        )
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT token_hash FROM sessions WHERE user_id=1"
            ).fetchone()
            assert row is not None
            digest = row["token_hash"]

        async def scenario() -> None:
            link = Link(
                asyncio.StreamReader(), "demo.processor", "demo.conversation.main"
            )
            link.refresh(
                {
                    "service": call.service,
                    "revision": 1,
                    "bindings": [
                        {
                            "id": "bound",
                            "provider": call.app_id,
                            "version": call.version,
                        }
                    ],
                }
            )
            gateway = Gateway(self.db, link)
            ctx = Context(
                1,
                digest,
                call,
                entry["policy_revision"],
                "bound",
                Needs(permissions=["records.read"]),
                time.monotonic() + 30,
                "active",
            )
            gateway.contexts["handle"] = ctx
            params: Object = {
                "service": "ear.context",
                "version": "1.0",
                "method": "read_records",
                "caller": {"module": call.app_id, "instance": "active"},
                "arguments": {"user_context": "handle", "filter": {}},
            }
            self.assertEqual((await gateway.resolve(params))["items"], [])
            with self.assertRaises(Rejected):
                await gateway.resolve(
                    params
                    | {"caller": {"module": call.app_id, "instance": "different"}}
                )
            ctx.deadline = time.monotonic() - 1
            with self.assertRaises(Rejected):
                await gateway.resolve(params)
            ctx.deadline = time.monotonic() + 30
            self.assertEqual(
                self.client.post(
                    "/api/dev0-1/auth/logout", headers=self.headers
                ).status_code,
                204,
            )
            with self.assertRaises(Rejected):
                await gateway.resolve(params)

        asyncio.run(scenario())
