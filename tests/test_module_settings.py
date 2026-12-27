"""个人业务设置不授予权限；设置快照以单次任务领取或应用调用为界。"""

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock

from fastapi.testclient import TestClient
from httpx2 import Response

from src.eupho_core.config import AuthConfig
from src.eupho_core.http.errors import ApiError
from src.eupho_core.modules.description import parse_app
from src.eupho_core.modules.settings import (
    SettingsChange,
    SettingsSchema,
    Target,
    personal_settings,
)
from src.eupho_core.processing.capabilities import DescribedProcessor, parse_description
from src.eupho_core.processing.consents import admit_processor
from src.eupho_core.processing.live_tasks import LiveRun, schedule
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.server import create_app
from src.tenon_rpc import Frame
from tests import test_raw_api
from tests.test_apps import BINDING, GRANTS, MODULES, sample
from tests.test_auth import (
    ACCOUNT,
    ADMIN_SETTINGS,
    CREDENTIALS,
    DEFAULT_SETTINGS,
    LOGIN,
    REGISTER,
    admin_headers,
    bearer,
)
from tests.test_live_tasks import NAME, OTHER, process

SETTINGS = "/api/dev0-2/users/me/module-settings/"
RULE: Frame = {
    "type": "number",
    "title": "阈值",
    "minimum": 0,
    "maximum": 1,
    "default": 0.5,
}
PROPS: Frame = {
    "threshold": RULE,
    "minimum_duration_ms": {
        "type": "integer",
        "title": "最短持续时间",
        "description": "毫秒",
        "minimum": 0,
        "default": 200,
    },
    "category_filter": {
        "type": "string",
        "title": "分类",
        "default": "all",
        "enum": ["all", "exclude_speech"],
    },
}
SCHEMA: Frame = {"type": "object", "properties": PROPS, "additionalProperties": False}
DEFAULTS: Frame = {key: rule["default"] for key, rule in PROPS.items()}
CUSTOM: Frame = DEFAULTS | {"threshold": 0.7, "category_filter": "exclude_speech"}


class DeclarationTest(TestCase):
    def test_missing_declaration_keeps_old_description_and_app_fingerprint(
        self,
    ) -> None:
        data = sample()
        app = parse_app(BINDING, data)
        content = app.description.model_dump(mode="json", exclude={"icon_base64"})
        self.assertNotIn("settings", content)
        content.update(
            module_id=BINDING.provider,
            module_version=BINDING.provider_version,
            icon_base64=None,
        )
        canonical = json.dumps(
            content, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        self.assertEqual(
            app.revision,
            hashlib.sha256(b"eupho.app.revision.v1\0" + canonical).hexdigest(),
        )
        self.assertNotIn("settings", process().description.model_dump())
        desc = parse_description(
            process().description.model_dump() | {"settings": SCHEMA}
        )
        self.assertIsNotNone(desc.settings)
        self.assertEqual(parse_description(desc.model_dump(exclude_none=True)), desc)
        invalid_schemas: list[object] = [
            None,
            False,
            [],
            SCHEMA | {"additionalProperties": 0},
            SCHEMA | {"properties": {}},
            {"properties": PROPS, "type": "object"},
            SCHEMA | {"required": list(PROPS)},
            SCHEMA | {"properties": {f"rule_{i}": RULE for i in range(33)}},
        ]
        for invalid in invalid_schemas:
            with self.subTest(value=invalid):
                with self.assertRaises(ValueError):
                    parse_app(BINDING, data | {"settings": invalid})
                with self.assertRaises(ValueError):
                    parse_description(
                        process().description.model_dump() | {"settings": invalid}
                    )

    def test_illegal_rules_reserved_names_and_size_limits(self) -> None:
        for key in (
            "__proto__",
            "prototype",
            "constructor",
            "user_id",
            "token",
            "subject",
            "permissions",
            "user_context",
            "bad-key",
            "Mixed",
            "x" * 65,
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                SettingsSchema.model_validate(SCHEMA | {"properties": {key: RULE}})
        invalid_rules: list[Frame] = [
            {"type": "integer", "title": "missing"},
            {"type": "number", "default": 0},
            RULE | {"type": "object"},
            RULE | {"title": " "},
            RULE | {"description": None},
            RULE | {"format": "url"},
            RULE | {"default": True},
            RULE | {"default": "0.5"},
            RULE | {"default": float("nan")},
            RULE | {"maximum": float("inf")},
            RULE | {"minimum": 0.6},
            RULE | {"maxLength": 3},
            RULE | {"enum": [0.5, 1.1]},
            RULE | {"enum": [0.5, 0.5]},
            RULE | {"enum": []},
            RULE | {"type": "integer"},
            RULE | {"type": "integer", "default": 0, "maximum": 1.0},
            {"type": "boolean", "default": 1, "title": "开关"},
            {"type": "boolean", "default": True, "minimum": 0, "title": "开关"},
            {"type": "string", "default": "a", "title": "标题", "minLength": 2},
            {"type": "string", "default": "a", "title": "标题", "enum": ["b"]},
            {"type": "string", "default": "x\0", "title": "标题"},
            {"type": "string", "default": "a", "title": "标题", "maxLength": False},
            {"type": "integer", "title": "计数", "default": 2**53},
        ]
        for rule in invalid_rules:
            with self.subTest(rule=rule), self.assertRaises(ValueError):
                SettingsSchema.model_validate(SCHEMA | {"properties": {"option": rule}})
        for rule in (
            RULE | {"description": "值" * 512},
            {"type": "string", "title": "文本", "default": "a" * 1024},
        ):
            with self.assertRaises(ValueError):
                SettingsSchema.model_validate(
                    SCHEMA | {"properties": {f"key_{i}": rule for i in range(12)}}
                )


class ModuleSettingsTest(test_raw_api.UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.online: dict[str, DescribedProcessor] = {}
        self.run1 = self.bind()
        runtime = Mock(spec=ProcessorRuntime)
        runtime.snapshot.side_effect = lambda: self.online.copy()
        runtime.on_upload.side_effect = lambda: schedule([self.run1])
        self.client = self.enterContext(
            TestClient(
                create_app(
                    self.db, AuthConfig(registration_enabled=True), runtime=runtime
                )
            )
        )

    def bind(self, schema: Frame | None = SCHEMA, name: str = NAME) -> LiveRun:
        candidate = process(name)
        if schema is not None:
            desc = parse_description(
                candidate.description.model_dump() | {"settings": schema}
            )
            candidate = DescribedProcessor(candidate.binding, desc)
        admit_processor(self.db, candidate, lambda: True)
        self.online[name] = candidate
        return LiveRun.start(candidate, lambda: self.online.get(name) is candidate)

    def read(self, name: str = NAME) -> Frame:
        response = self.client.get(
            SETTINGS + name, headers=self.headers
        ).raise_for_status()
        self.assertIn("no-store", response.headers["cache-control"])
        return response.json()

    def write(self, revision: str, values: Frame, name: str = NAME) -> Response:
        return self.client.put(
            SETTINGS + name,
            headers=self.headers,
            json={"base_settings_revision": revision, "settings": values},
        )

    def entry(self) -> Frame:
        entries = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        return next(row for row in entries if row["id"] == NAME)

    def approve(self, revision: str) -> Response:
        return self.client.put(
            f"{GRANTS}/{NAME}",
            headers=self.headers,
            json={"base_policy_revision": revision, "confirm_inputs": True},
        )

    def test_instance_settings_do_not_share_personal_values_or_revisions(self) -> None:
        admin = admin_headers(self.db, self.client)
        saved = (
            self.write(self.read()["settings_revision"], CUSTOM)
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            self.client.get(ADMIN_SETTINGS, headers=admin).json(), DEFAULT_SETTINGS
        )
        updated = DEFAULT_SETTINGS | {"session_days": 7}
        self.client.put(ADMIN_SETTINGS, headers=admin, json=updated).raise_for_status()
        self.assertEqual(self.read(), saved)
        self.write(saved["settings_revision"], DEFAULTS).raise_for_status()
        self.assertEqual(self.client.get(ADMIN_SETTINGS, headers=admin).json(), updated)

    def test_independent_from_grants_scope_and_user(self) -> None:
        self.assertEqual(self.client.get(SETTINGS + NAME).status_code, 401)
        initial = self.read()
        self.assertEqual(
            set(initial), {"id", "settings_schema", "settings", "settings_revision"}
        )
        self.assertEqual(initial["settings_schema"], SCHEMA)
        self.assertEqual(initial["settings"], DEFAULTS)
        entry = self.entry()
        self.assertTrue(entry["has_settings"])
        self.assertFalse(
            {"settings", "settings_schema", "settings_revision"} & entry.keys()
        )
        self.assertEqual(self.write(entry["policy_revision"], CUSTOM).status_code, 409)
        self.assertEqual(self.approve(initial["settings_revision"]).status_code, 409)
        saved = (
            self.write(initial["settings_revision"], CUSTOM).raise_for_status().json()
        )
        self.assertEqual(self.read(), saved)
        self.assertEqual(saved["settings"], CUSTOM)
        self.assertEqual(self.entry(), entry)
        self.assertEqual(
            self.client.get(GRANTS, headers=self.headers).json(), {"grants": []}
        )
        self.put(self.data).raise_for_status()
        self.assertIsNone(self.run1.claim(self.db))
        self.bind(name=OTHER)
        self.assertEqual(self.read(OTHER)["settings"], DEFAULTS)
        self.assertEqual(
            self.write(saved["settings_revision"], CUSTOM, OTHER).status_code, 409
        )
        self.client.post(
            REGISTER, json=ACCOUNT | {"username": "other"}
        ).raise_for_status()
        self.headers = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "other"})
            .raise_for_status()
            .json()["access_token"]
        )
        self.assertEqual(self.read()["settings"], DEFAULTS)
        self.assertEqual(
            self.write(saved["settings_revision"], CUSTOM).status_code, 409
        )

    def test_snapshot_at_claim_not_upload_and_revoke_does_not_clear_values(
        self,
    ) -> None:
        initial = self.read()
        approved = (
            self.approve(self.entry()["policy_revision"]).raise_for_status().json()
        )
        self.assertTrue(approved["has_settings"])
        self.put(self.data).raise_for_status()
        saved = (
            self.write(initial["settings_revision"], CUSTOM).raise_for_status().json()
        )
        self.assertEqual(self.entry(), approved)
        attempt = self.run1.claim(self.db)
        assert attempt is not None
        self.assertEqual(attempt.settings, CUSTOM)
        self.assertNotIn("exclude_speech", repr(attempt))
        changed = (
            self.write(saved["settings_revision"], DEFAULTS).raise_for_status().json()
        )
        self.assertEqual(attempt.settings, CUSTOM)
        self.put(test_raw_api.capture(test_raw_api.SAMPLE)).raise_for_status()
        other = self.run1.claim(self.db)
        assert other is not None
        self.assertEqual(other.settings, DEFAULTS)
        (grant,) = self.client.get(GRANTS, headers=self.headers).json()["grants"]
        self.assertNotIn("settings", grant)
        self.client.delete(
            f"{GRANTS}/{NAME}",
            headers=self.headers,
            params={"base_policy_revision": grant["policy_revision"]},
        ).raise_for_status()
        self.assertEqual(self.read(), changed)
        self.assertEqual(attempt.settings, CUSTOM)
        self.assertNotIn(
            "settings",
            self.client.get("/api/dev0-2/processing", headers=self.headers).text,
        )

    def test_binding_change_schema_invalidation_and_no_revival(self) -> None:
        saved = (
            self.write(self.read()["settings_revision"], CUSTOM)
            .raise_for_status()
            .json()
        )
        self.online.clear()
        self.assertEqual(
            self.client.get(SETTINGS + NAME, headers=self.headers).status_code, 503
        )
        self.assertEqual(
            self.write(saved["settings_revision"], DEFAULTS).status_code, 503
        )
        self.bind()
        self.assertEqual(self.read()["settings"], CUSTOM)
        conflict = self.write(saved["settings_revision"], DEFAULTS)
        self.assertEqual(conflict.status_code, 409)
        self.assertTrue(conflict.json()["type"].endswith("/settings-conflict"))
        self.bind(SCHEMA | {"properties": {"threshold": RULE | {"default": 0.9}}})
        self.assertEqual(self.read()["settings"], {"threshold": 0.9})
        self.bind()
        self.assertEqual(self.read()["settings"], DEFAULTS)
        self.bind(None)
        self.assertNotIn("has_settings", self.entry())
        self.assertEqual(
            self.client.get(SETTINGS + NAME, headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.write(saved["settings_revision"], CUSTOM).status_code, 404
        )

    def test_two_first_writes_and_failed_final_binding_check(self) -> None:
        revision = self.read()["settings_revision"]
        gate = Barrier(2, timeout=5)

        def change(value: float) -> int:
            gate.wait()
            return self.write(revision, DEFAULTS | {"threshold": value}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(change, [0.2, 0.8])), [200, 409])
        saved = self.read()
        self.assertIn(saved["settings"]["threshold"], (0.2, 0.8))
        target = Target(
            NAME,
            "processor",
            self.online[NAME].generation,
            SettingsSchema.model_validate(SCHEMA),
        )
        form = SettingsChange(
            base_settings_revision=saved["settings_revision"], settings=CUSTOM
        )
        checks = iter((True, False))
        with self.assertRaises(ApiError):
            personal_settings(self.db, 1, target, form, lambda: next(checks))
        self.assertEqual(self.read(), saved)

    def test_strict_complete_replacement_and_private_errors(self) -> None:
        original = self.read()
        revision = original["settings_revision"]
        for values in (
            {"threshold": 0.5},
            CUSTOM | {"threshold": False},
            CUSTOM | {"threshold": "0.6"},
            CUSTOM | {"threshold": 1.1},
            CUSTOM | {"minimum_duration_ms": 1.0},
            CUSTOM | {"minimum_duration_ms": -1},
            CUSTOM | {"category_filter": "private-diagnostics"},
            CUSTOM | {"category_filter": None},
            CUSTOM | {"category_filter": ["private-diagnostics"]},
            CUSTOM | {"user_id": 2},
            CUSTOM | {"permissions": "x"},
        ):
            response = self.write(revision, values)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn("private-diagnostics", response.text)
        for literal, code in (
            ("1e999", 422),
            ("NaN", 422),
            ('0.1,"threshold":0.4', 400),
        ):
            body = json.dumps(
                {"base_settings_revision": revision, "settings": DEFAULTS}
            ).replace("0.5", literal)
            self.assertEqual(
                self.client.put(
                    SETTINGS + NAME,
                    headers=self.headers | {"content-type": "application/json"},
                    content=body,
                ).status_code,
                code,
            )
        self.assertEqual(
            self.write(
                revision, DEFAULTS | {"category_filter": "a" * 17000}
            ).status_code,
            413,
        )
        self.assertEqual(self.read(), original)
