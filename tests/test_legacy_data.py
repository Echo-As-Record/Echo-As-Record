"""旧客户端只借用基础资源，不复活曾经的模块或任务写入口。"""

import json
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid7

from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.eupho_core.common import API_PREFIX
from src.eupho_core.config import ServerConfig
from src.eupho_core.processing.consents import admit_processor
from src.eupho_core.processing.live_tasks import LiveRun, schedule
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.server import create_app
from tests import support
from tests.test_auth import (
    ACCOUNT,
    ADMIN_SETTINGS,
    CREDENTIALS,
    DEFAULT_SETTINGS,
    admin_headers,
    bearer,
)
from tests.test_live_tasks import NAME, process
from tests.test_raw_api import SAMPLE, capture

OLD = "/api/dev0-1"


class LegacyConfigTest(TestCase):
    def test_off_by_default_and_no_mock_advertisement(self) -> None:
        self.assertFalse(ServerConfig().legacy_data_api)
        with self.assertRaises(ValidationError):
            ServerConfig.model_validate({"legacy_data_api": "yes"})
        with TestClient(create_app(None, legacy_data_api=True)) as c:
            self.assertEqual(c.get("/info").json()["api_versions"], ["dev0-3"])
            self.assertEqual(c.get(OLD + "/users/me").status_code, 404)


class LegacyDataTest(support.DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.service = create_app(self.db, legacy_data_api=True)
        self.client = self.enterContext(TestClient(self.service))

    def test_only_data_routes_with_limits_and_no_implicit_aliases(self) -> None:
        actual = {
            path.removeprefix(OLD): set(routes)
            for path, routes in self.service.openapi()["paths"].items()
            if path.startswith(OLD)
        }
        self.assertEqual(
            actual,
            {
                "/auth/register": {"post"},
                "/auth/login": {"post"},
                "/auth/logout": {"post"},
                "/users/me": {"get"},
                "/raw-data": {"get"},
                "/raw-data/{raw_data_id}": {"put", "get"},
                "/raw-data/{raw_data_id}/file": {"get"},
                "/records": {"get"},
                "/records/{record_id}": {"get", "patch", "delete"},
            },
        )
        for path in actual:
            for operation in self.service.openapi()["paths"][OLD + path].values():
                self.assertTrue(operation["deprecated"])
        c = self.client
        self.assertEqual(
            c.get("/info").json()["api_versions"], ["dev0-3", "dev0-2", "dev0-1"]
        )
        for suffix in (
            "/modules",
            "/users/me/module-grants",
            "/users/me/module-settings/lab.meter.main",
            "/processing",
            "/processing/" + str(uuid7()),
            "/processors/demo.speech.main/access",
        ):
            self.assertEqual(c.get(OLD + suffix).status_code, 404)
        self.assertEqual(c.post(OLD + "/app-calls", json={}).status_code, 404)
        previous = "/api/dev0-2"
        self.assertEqual(
            {
                path.removeprefix(previous): set(routes)
                for path, routes in self.service.openapi()["paths"].items()
                if path.startswith(previous)
            },
            actual
            | {"/processing": {"get", "post"}, "/processing/{processing_id}": {"get"}},
        )
        self.assertEqual(c.get(previous + "/modules").status_code, 404)
        self.assertEqual(c.post(previous + "/app-calls", json={}).status_code, 404)
        for prefix in (API_PREFIX, OLD, previous):
            self.assertEqual(
                c.put(prefix + "/modules/demo.speech.main/access", json={}).status_code,
                404,
            )
            retired = f"{prefix}/raw-data/{uuid7()}/processing/demo.speech.main"
            self.assertEqual(c.get(retired).status_code, 404)
            self.assertEqual(c.post(retired, json={}).status_code, 404)
            self.assertEqual(c.get(prefix + "/raw-data").status_code, 401)
            self.assertEqual(
                c.post(prefix + "/auth/login", content=b"x" * 16385).status_code, 413
            )
            self.assertEqual(
                c.patch(
                    prefix + "/records/" + str(uuid7()),
                    content=iter([b"0" * (512 * 1024 + 1)]),
                    headers={"content-type": "application/json"},
                ).status_code,
                413,
            )

    def test_legacy_uses_live_settings_but_cannot_manage_them(self) -> None:
        c = self.client
        admin = admin_headers(self.db, c)
        old_settings = OLD + "/admin/settings"
        self.assertEqual(c.get(old_settings, headers=admin).status_code, 404)
        self.assertEqual(
            c.put(old_settings, headers=admin, json=DEFAULT_SETTINGS).status_code,
            404,
        )
        self.assertEqual(c.post(OLD + "/auth/register", json=ACCOUNT).status_code, 403)
        settings = {
            "registration_enabled": True,
            "session_days": 1,
            "max_upload_bytes": len(SAMPLE) - 1,
        }
        c.put(ADMIN_SETTINGS, headers=admin, json=settings).raise_for_status()
        c.post(OLD + "/auth/register", json=ACCOUNT).raise_for_status()
        login = c.post(OLD + "/auth/login", json=CREDENTIALS).raise_for_status().json()
        expires = datetime.fromisoformat(login["expires_at"])
        self.assertAlmostEqual(
            expires - datetime.now(UTC),
            timedelta(days=1),
            delta=timedelta(minutes=1),
        )
        c.headers.update(bearer(login["access_token"]))
        data = capture(SAMPLE)
        path = f"{OLD}/raw-data/{data['id']}"
        for limit, status in ((len(SAMPLE) - 1, 413), (len(SAMPLE), 201)):
            c.put(
                ADMIN_SETTINGS,
                headers=admin,
                json=settings | {"max_upload_bytes": limit},
            ).raise_for_status()
            result = c.put(
                path,
                data={"metadata": json.dumps(data)},
                files={"file": ("sample.csv", SAMPLE)},
            )
            self.assertEqual(result.status_code, status)

    def test_shared_identity_receipt_record_edits_and_logout(self) -> None:
        support.enable_registration(self.db)
        c = self.client
        owner = c.post(OLD + "/auth/register", json=ACCOUNT).raise_for_status().json()
        auth = bearer(
            c.post(OLD + "/auth/login", json=CREDENTIALS)
            .raise_for_status()
            .json()["access_token"]
        )
        c.headers.update(auth)
        data = capture(SAMPLE)
        path = "/raw-data/" + str(data["id"])

        def put(prefix: str) -> dict[str, object]:
            return (
                c.put(
                    prefix + path,
                    data={"metadata": json.dumps(data)},
                    files={"file": ("data.csv", SAMPLE)},
                )
                .raise_for_status()
                .json()
            )

        receipt = put(OLD)
        self.assertEqual(put(API_PREFIX), receipt)
        for prefix in (OLD, API_PREFIX):
            self.assertEqual(c.get(prefix + "/users/me").json(), owner)
            detail = c.get(prefix + path).raise_for_status()
            self.assertIn("no-store", detail.headers["cache-control"])
            self.assertEqual(
                c.get(prefix + "/raw-data").json()["items"], [detail.json()]
            )
            self.assertEqual(c.get(prefix + path + "/file").content, SAMPLE)
        (base,) = c.get(OLD + "/records").json()["items"]
        record = "/records/" + base["id"]
        edited = (
            c.patch(
                OLD + record,
                params={"base_revision": base["revision"]},
                json={"content": "旧端编辑"},
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(c.get(API_PREFIX + record).json(), edited)
        self.assertEqual(
            c.delete(
                API_PREFIX + record, params={"base_revision": base["revision"]}
            ).status_code,
            409,
        )
        self.assertEqual(
            c.delete(
                OLD + record, params={"base_revision": edited["revision"]}
            ).status_code,
            204,
        )
        self.assertEqual(put(OLD), receipt)
        self.assertEqual(c.get(API_PREFIX + "/records").json()["items"], [])
        self.assertEqual(c.post(OLD + "/auth/logout").status_code, 204)
        self.assertEqual(c.get(API_PREFIX + "/users/me").status_code, 401)
        c.post(
            API_PREFIX + "/auth/register", json=ACCOUNT | {"username": "beta"}
        ).raise_for_status()
        c.headers.update(
            bearer(
                c.post(
                    API_PREFIX + "/auth/login", json=CREDENTIALS | {"username": "beta"}
                )
                .raise_for_status()
                .json()["access_token"]
            )
        )
        self.assertEqual(c.get(OLD + path + "/file").status_code, 404)

    def test_legacy_upload_does_not_skip_user_policy_or_duplicate_dispatch(
        self,
    ) -> None:
        item = process()

        def current() -> bool:
            return True

        admit_processor(self.db, item, current)
        live = LiveRun.start(item, current)
        runtime = Mock(spec=ProcessorRuntime)
        runtime.snapshot.return_value = {NAME: item}
        runtime.on_upload.return_value = schedule([live])
        support.enable_registration(self.db)
        with TestClient(
            create_app(self.db, runtime=runtime, legacy_data_api=True)
        ) as c:
            c.post(OLD + "/auth/register", json=ACCOUNT).raise_for_status()
            c.headers.update(
                bearer(
                    c.post(OLD + "/auth/login", json=CREDENTIALS)
                    .raise_for_status()
                    .json()["access_token"]
                )
            )

            def upload() -> None:
                data = capture(SAMPLE)
                for prefix, status in [(OLD, 201), (API_PREFIX, 200)]:
                    self.assertEqual(
                        c.put(
                            f"{prefix}/raw-data/{data['id']}",
                            data={"metadata": json.dumps(data)},
                            files={"file": ("sample.csv", SAMPLE)},
                        ).status_code,
                        status,
                    )

            upload()
            (module,) = c.get(API_PREFIX + "/modules").json()["modules"]
            c.put(
                API_PREFIX + "/users/me/module-grants/" + NAME,
                json={
                    "base_policy_revision": module["policy_revision"],
                    "confirm_inputs": True,
                },
            ).raise_for_status()
            upload()
            (task,) = c.get(API_PREFIX + "/processing").json()["items"]
            self.assertEqual((task["processor"], task["status"]), (NAME, "queued"))
            self.assertEqual(c.get(OLD + "/processing").status_code, 404)
