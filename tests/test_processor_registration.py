"""合成外部包只登记、不运行；HTTP 收件与授权，直接领取任务验收输出。"""

from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid7

from httpx2 import Response

from src.ear_core.modules.installation import register_processor, withdraw
from src.ear_core.modules.models import Object
from src.ear_core.processing.worker import Claim, authorized_source, claim_next, finish
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer
from tests.test_processing import MODULES, RECORDS, TASKS
from tests.test_raw_api import ROOT, SAMPLE, UploadCase, capture

PROCESSOR = "lab.decode.main"
ANY_IMU = '{type="imu"}'
CSV = '{type="imu", unformatted=true, media_types=["text/csv"]}'
FORMAT = """formats = [
  {name="lab.reading.v1", definition={type="object", properties={count={type="integer"}}, required=["count"]}, template="计数 {count}"},
]"""
READING: dict[str, object] = {
    "started_at": "2026-12-17T10:00:00Z",
    "ended_at": None,
    "type": "reading",
    "evidence": "computed",
    "format": "lab.reading.v1",
    "data": {"count": 2},
}


class ProcessorRegistrationTest(UploadCase):
    def package(
        self,
        inputs: str = ANY_IMU,
        *,
        version: str = "1.0.0",
        name: str = "decode",
        formats: str = FORMAT,
    ) -> Path:
        root = self.base / str(uuid7())
        root.mkdir()
        run = root / "run"
        run.write_text('#!/bin/sh\ntouch "$(dirname "$0")/executed"\nexit 1\n')
        run.chmod(0o700)
        (root / "package.toml").write_text(
            f'''manifest_version = 1
[package]
namespace = "lab"
id = "{name}"
version = "{version}"
[[modules]]
id = "main"
name = "合成计数"
version = "{version}"
protocol = "1.0"
command = ["./run"]
[modules.provides]
"lab.{name}" = ["1.0"]
[modules.extensions.ear]
version = 1
role = "processor"
[modules.extensions.ear.processor]
service = "lab.{name}"
version = "1.0"
inputs = [{inputs}]
outputs = [
  {{type="reading", evidence="computed", format="lab.reading.v1"}},
  {{type="note", evidence="observed"}},
]
{formats}
''',
            encoding="utf-8",
        )
        return root

    def get(self, path: str, **params: str) -> Object:
        response = self.client.get(path, headers=self.headers, params=params)
        return response.raise_for_status().json()

    def module(self, processor: str = PROCESSOR) -> Object:
        entries = self.get(MODULES)["modules"]
        return next(entry for entry in entries if entry["id"] == processor)

    def configure(
        self, enabled: bool = True, *, confirm: bool = False, processor: str = PROCESSOR
    ) -> Object:
        entry = self.module(processor)
        body: Object = {
            "enabled": enabled,
            "base_policy_revision": entry["policy_revision"],
            "granted_permissions": [],
        }
        if confirm:
            body["confirm_processor_inputs"] = True
        path = f"{MODULES}/{entry['installation_id']}/access"
        response = self.client.put(path, headers=self.headers, json=body)
        return response.raise_for_status().json()

    def upload(self, **fields: object) -> str:
        source = capture(SAMPLE) | fields
        self.put(source).raise_for_status()
        return str(source["id"])

    def submit(self, source: str, revision: str) -> Response:
        return self.client.post(
            f"{ROOT}/{source}/processing/{PROCESSOR}",
            headers=self.headers,
            json={
                "request_id": str(uuid7()),
                "policy_revision": revision,
                "retry_processing_id": None,
            },
        )

    def claim(self, source: str, processor: str = PROCESSOR) -> Claim:
        claim = claim_next(self.db, processor)
        assert claim is not None
        self.assertEqual((claim.user_id, claim.task.raw_data_id), (1, UUID(source)))
        return claim

    def results(self, claim: Claim) -> list[Object]:
        return self.get(RECORDS, processing_id=str(claim.task.id))["items"]

    def test_static_registration_matching_and_account_isolation(self) -> None:
        ambiguous = self.package(
            '{type="imu", unformatted=true, formats=["lab.imu.v1"]}'
        )
        with self.assertRaises(ValueError):
            register_processor(self.db, ambiguous)
        # v1 CSV 同时命中后两组；v2 则必须为 CSV。
        root = self.package(
            CSV
            + ', {type="imu", formats=["lab.imu.v1","lab.imu.v2"], media_types=["text/csv"]}, '
            '{type="imu", formats=["lab.imu.v1"]}'
        )
        delivery = register_processor(self.db, root)
        self.assertEqual(register_processor(self.db, root), delivery)
        entry = self.module()
        self.assertFalse((root / "executed").exists())
        self.assertFalse(entry["enabled"])
        self.assertFalse(entry["input_confirmation_required"])
        processor = entry["processor"]
        self.assertEqual(
            (processor["service"], processor["version"]), ("lab.decode", "1.0")
        )
        self.assertEqual(len(processor["inputs"]), 3)
        self.assertEqual(entry["availability"], "unavailable")
        # 运行期只读数据库快照，不再解析安装目录。
        (root / "package.toml").write_text("not a manifest")
        self.assertEqual(self.module(), entry)
        self.assertEqual({r["type"] for r in processor["outputs"]}, {"reading", "note"})
        legacy = f"/api/dev0-1/processors/{PROCESSOR}/access"
        self.assertTrue(self.client.get(legacy, headers=self.headers).is_client_error)
        self.assertTrue(
            self.client.put(
                legacy,
                headers=self.headers,
                json={"enabled": True, "policy_revision": None},
            ).is_client_error
        )

        self.put(self.data).raise_for_status()
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        revision = self.configure()["policy_revision"]
        self.put(self.data).raise_for_status()
        wrong = self.upload(format="lab.imu.v2", media_type="text/plain")
        self.upload(format="lab.imu.v3")
        self.upload(type="gps")
        self.upload(media_type=None)
        self.assertTrue(self.submit(wrong, revision).is_client_error)
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        history = str(self.data["id"])
        task = self.submit(history, revision).raise_for_status().json()
        claim = self.claim(history)
        self.assertEqual(task["id"], str(claim.task.id))
        self.assertTrue(finish(self.db, claim, []))

        self.client.post(
            REGISTER, json=ACCOUNT | {"username": "other"}
        ).raise_for_status()
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "other"})
            .raise_for_status()
            .json()["access_token"]
        )
        self.assertTrue(
            self.client.get(f"{TASKS}/{claim.task.id}", headers=other).is_client_error
        )
        for version in ("v1", "v2"):
            source = capture(SAMPLE) | {"format": f"lab.imu.{version}"}
            self.put(source, headers=other).raise_for_status()
            self.put(source).raise_for_status()
            self.put(source).raise_for_status()
            self.assertTrue(finish(self.db, self.claim(str(source["id"])), []))
            self.assertIsNone(claim_next(self.db, PROCESSOR))

    def test_expansion_requires_confirmation_and_narrowing_takes_effect(self) -> None:
        installation, revision = register_processor(self.db, self.package(CSV))
        old = self.configure()
        same, expanded = register_processor(
            self.db, self.package(version="2.0.0"), revision
        )
        self.assertEqual(same, installation)
        self.assertNotEqual(expanded, revision)
        entry = self.module()
        self.assertTrue(entry["enabled"])
        self.assertTrue(entry["input_confirmation_required"])
        allowed = self.upload()
        self.assertTrue(finish(self.db, self.claim(allowed), []))
        self.assertTrue(self.submit(allowed, old["policy_revision"]).is_client_error)
        blocked = self.upload(format="lab.imu.v1")
        self.upload(media_type="text/plain")
        denied = self.submit(blocked, entry["policy_revision"])
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(denied.json()["type"].endswith("/processor-input-denied"))
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.configure(False)
        resumed = self.configure()
        self.assertTrue(resumed["enabled"])
        self.assertTrue(resumed["input_confirmation_required"])
        self.upload(format="lab.imu.v1")
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.submit(allowed, resumed["policy_revision"]).raise_for_status()
        self.assertTrue(finish(self.db, self.claim(allowed), []))
        confirmed = self.configure(confirm=True)
        self.assertFalse(confirmed["input_confirmation_required"])
        self.assertNotEqual(confirmed["policy_revision"], resumed["policy_revision"])
        self.assertEqual(
            self.submit(blocked, resumed["policy_revision"]).status_code, 409
        )
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.assertTrue(
            finish(self.db, self.claim(self.upload(format="lab.imu.v1")), [])
        )

        _, narrow = register_processor(
            self.db, self.package(CSV, version="3.0.0"), expanded
        )
        entry = self.module()
        self.assertTrue(entry["enabled"])
        self.assertFalse(entry["input_confirmation_required"])
        self.upload(format="lab.imu.v1")
        self.assertTrue(self.submit(blocked, entry["policy_revision"]).is_client_error)
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.assertTrue(finish(self.db, self.claim(self.upload()), []))

        register_processor(self.db, self.package(version="4.0.0"), narrow)
        self.assertTrue(self.module()["input_confirmation_required"])
        self.assertEqual(
            self.submit(blocked, self.module()["policy_revision"]).status_code, 403
        )

    def test_user_confirmation_does_not_grant_other_accounts_or_change_claim_source(
        self,
    ) -> None:
        installation, revision = register_processor(self.db, self.package(CSV))
        self.configure()
        self.client.post(
            REGISTER, json=ACCOUNT | {"username": "second"}
        ).raise_for_status()
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "second"})
            .raise_for_status()
            .json()["access_token"]
        )
        path = f"{MODULES}/{installation}"
        initial = self.client.get(path, headers=other).raise_for_status().json()
        consent: Object = {
            "base_policy_revision": initial["policy_revision"],
            "enabled": True,
            "granted_permissions": [],
        }
        self.client.put(
            path + "/access", headers=other, json=consent
        ).raise_for_status()
        register_processor(self.db, self.package(version="1.1.0"), revision)
        self.assertEqual(
            self.client.put(
                path + "/access",
                headers=other,
                json=consent | {"confirm_processor_inputs": True},
            ).status_code,
            409,
        )
        self.configure(confirm=True)
        self.assertTrue(
            self.client.get(path, headers=other).json()["input_confirmation_required"]
        )
        data = capture(SAMPLE) | {"media_type": "text/plain"}
        self.put(data, headers=other).raise_for_status()
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.put(data).raise_for_status()
        a = self.claim(str(data["id"]))
        b = self.claim(self.upload())
        forged = replace(
            a, task=a.task.model_copy(update={"raw_data_id": b.task.raw_data_id})
        )
        self.assertIsNone(authorized_source(self.db, forged))
        self.assertFalse(finish(self.db, forged, [READING]))
        self.assertTrue(finish(self.db, a, [READING]))
        self.assertEqual(self.results(a)[0]["raw_data_id"], data["id"])
        self.assertEqual(self.results(b), [])
        self.configure(False)
        self.assertFalse(finish(self.db, b, [READING]))

    def test_unknown_reference_does_not_publish_partial_formats(self) -> None:
        root = self.package()
        path = root / "package.toml"
        manifest = path.read_text().replace(
            'type="note",', 'type="note", format="missing.note.v1",'
        )
        self.assertIn('format="missing.note.v1"', manifest)
        path.write_text(manifest)
        with self.assertRaisesRegex(ValueError, "unregistered output format"):
            register_processor(self.db, root)
        with self.db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM record_formats WHERE format='lab.reading.v1'"
                ).fetchone()
            )
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM module_installations WHERE id=%s", (PROCESSOR,)
                ).fetchone()
            )

    def test_pending_work_blocks_delivery_changes(self) -> None:
        installation, revision = register_processor(self.db, self.package())
        self.configure()
        source = self.upload()
        upgrade = self.package(version="2.0.0")
        with self.assertRaises(ValueError):
            register_processor(self.db, upgrade, revision)
        claim = self.claim(source)
        with self.assertRaises(ValueError):
            withdraw(self.db, installation, revision)
        with self.assertRaises(ValueError):
            register_processor(self.db, upgrade, revision)
        self.assertTrue(finish(self.db, claim, []))
        self.assertEqual(
            register_processor(self.db, upgrade, revision)[0], installation
        )

    def test_output_combinations_history_and_reinstallation(self) -> None:
        root = self.package()
        delivery = register_processor(self.db, root)
        self.configure()
        claim = self.claim(self.upload())
        note: dict[str, object] = {
            "started_at": READING["started_at"],
            "ended_at": None,
            "type": "note",
            "evidence": "observed",
            "content": "合成备注",
        }
        for invalid in (
            READING | {"evidence": "observed"},
            READING | {"type": "note"},
            note | {"type": "reading", "evidence": "computed"},
            READING | {"data": {"count": False}},
        ):
            with self.subTest(row=invalid), self.assertRaises(ValueError):
                finish(self.db, claim, [note, invalid])
        self.assertEqual(self.results(claim), [])
        self.assertTrue(finish(self.db, claim, [note, READING]))
        withdraw(self.db, *delivery)
        rows = self.results(claim)
        self.assertEqual({row["content"] for row in rows}, {"合成备注", "计数 2"})
        task = self.get(f"{TASKS}/{claim.task.id}")
        self.assertEqual((task["status"], task["result_count"]), ("succeeded", 2))
        new, _ = register_processor(self.db, root)
        self.assertNotEqual(new, delivery[0])
        self.assertFalse(self.module()["enabled"])
        self.upload()
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        self.assertEqual(self.results(claim), rows)

    def test_format_conflict_rolls_back_and_reference_is_reusable(self) -> None:
        delivery = register_processor(self.db, self.package())
        current = self.configure()
        conflict = self.package(
            CSV, version="2.0.0", formats=FORMAT.replace("计数", "冲突")
        )
        with self.assertRaises(ValueError):
            register_processor(self.db, conflict, delivery[1])
        self.assertEqual(self.module(), current)
        withdraw(self.db, *delivery)
        register_processor(self.db, self.package(name="reuse", formats=""))
        self.configure(processor="lab.reuse.main")
        claim = self.claim(self.upload(), "lab.reuse.main")
        self.assertTrue(finish(self.db, claim, [READING]))
        (row,) = self.results(claim)
        self.assertEqual(
            (row["producer"], row["content"]), ("lab.reuse.main", "计数 2")
        )
