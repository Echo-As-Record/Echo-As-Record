"""v4 转写原地切换：管理员审核、无在途工作、保存历史、用户授权不扩大。"""

from uuid import UUID, uuid7

from modules.speech.audio_layout import RATE
from modules.speech.delivery import inspect_speech
from modules.speech.speech_contract import (
    FIXTURE,
    FORMAT,
    candidate,
    schema,
)
from src.ear_core.auth import create_admin
from src.ear_core.http.errors import ApiError
from src.ear_core.modules.catalog import lookup
from src.ear_core.modules.installation import (
    register_processor,
    register_speech,
    requirements,
    upgrade_builtin,
)
from src.ear_core.processing import grants
from src.ear_core.processing.registry import SPEECH, executable_registrations
from src.ear_core.processing.tasks import (
    DISABLED,
    STALE,
    Access,
    RunRequest,
    access,
    request_run,
    task_by_id,
)
from src.ear_core.processing.worker import claim_next, finish, task_authorized
from src.ear_core.records.storage import register_format
from tests.test_auth import PASSWORD
from tests.test_processing import RECORDS, install_v4_processor
from tests.test_processor_delivery import proof, restamp
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata, speech_package, synthetic


class BuiltinUpgradeTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.package = speech_package(self.base)
        self.digest = inspect_speech(self.package).fingerprint
        self.installation, self.revision = install_v4_processor(self.db, SPEECH.id)
        # 旧转写安装已有格式定义，升级前即可按旧交付生成并回读历史记录。
        with self.db.connect() as conn:
            register_format(conn, FORMAT, schema(), "{text}")
        self.payload = b"sample"
        self.row = candidate(
            synthetic(self.payload).started_at,
            FIXTURE,
            0,
            (0, RATE),
            {
                "first_frame": 0,
                "after_frame": RATE,
                "speaker": "S01",
                "text": "fixture",
            },
        )

    def upload(self) -> UUID:
        item = metadata(self.payload)
        self.put(item, self.payload).raise_for_status()
        return UUID(item["id"])

    def test_upgrade_requires_exact_admin_revision_and_no_active_tasks(self) -> None:
        self.assertEqual(executable_registrations(self.db), [])
        self.assertNotIn(SPEECH.service, requirements(self.db))
        with self.assertRaises(ValueError):
            register_processor(
                self.db, self.package, self.revision, expected_fingerprint=self.digest
            )
        with self.assertRaisesRegex(ValueError, "expected delivery changed"):
            upgrade_builtin(
                self.db, self.package, uuid7(), expected_fingerprint=self.digest
            )
        old = access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        raw = self.upload()
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            upgrade_builtin(
                self.db, self.package, self.revision, expected_fingerprint=self.digest
            )
        first = claim_next(self.db, SPEECH.id)
        assert first and old.policy_revision
        self.assertEqual(first.task.processor_version, "0.1.0")
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            upgrade_builtin(
                self.db, self.package, self.revision, expected_fingerprint=self.digest
            )
        self.assertEqual(access(self.db, 1, SPEECH), old)
        self.assertTrue(finish(self.db, first, [self.row]))
        old_result = task_by_id(self.db, 1, first.task.id)
        rows = self.client.get(
            RECORDS, headers=self.headers, params={"processing_id": str(first.task.id)}
        ).json()["items"]
        (historical,) = rows
        self.assertEqual(
            (
                historical["producer"],
                historical["producer_version"],
                historical["content"],
            ),
            (SPEECH.id, "0.1.0", "fixture"),
        )
        before = lookup(self.db, 1, self.installation)
        beta = create_admin(self.db, "other", PASSWORD)
        off = access(
            self.db, beta.id, SPEECH, Access(enabled=False, policy_revision=None)
        )
        identity, new = upgrade_builtin(
            self.db, self.package, self.revision, expected_fingerprint=self.digest
        )
        self.assertEqual(identity, self.installation)
        self.assertNotEqual(new, self.revision)
        self.assertEqual(
            register_processor(self.db, self.package, expected_fingerprint=self.digest),
            (identity, new),
        )
        with self.assertRaises(ValueError):
            upgrade_builtin(
                self.db, self.package, self.revision, expected_fingerprint=self.digest
            )
        after = lookup(self.db, 1, self.installation)
        # 旧快照把两种媒体类型写在同一条规则，迁移后的授权按组合逐条展示。
        self.assertEqual(before.granted_inputs, SPEECH.spec.inputs)
        self.assertEqual(
            after.granted_inputs, grants.describe(grants.atoms(SPEECH.spec))
        )
        self.assertNotEqual(after.policy_revision, before.policy_revision)
        self.assertTrue(after.enabled)
        self.assertFalse(after.input_confirmation_required)
        disabled = lookup(self.db, beta.id, self.installation)
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.granted_inputs, [])
        self.assertNotEqual(
            off.policy_revision, access(self.db, beta.id, SPEECH).policy_revision
        )
        self.assertEqual(task_by_id(self.db, 1, first.task.id), old_result)
        self.assertEqual(
            self.client.get(
                RECORDS,
                headers=self.headers,
                params={"processing_id": str(first.task.id)},
            ).json()["items"],
            rows,
        )
        self.assertFalse(finish(self.db, first, []))
        for rev in (old.policy_revision, before.policy_revision):
            with self.assertRaises(ApiError) as error:
                request_run(
                    self.db,
                    1,
                    raw,
                    SPEECH.id,
                    RunRequest(
                        request_id=uuid7(),
                        policy_revision=rev,
                        retry_processing_id=None,
                    ),
                )
            self.assertEqual(error.exception.definition, STALE)
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        self.assertIn('service = "demo.speech"', requirements(self.db))
        new_raw = self.upload()
        (entry,) = executable_registrations(self.db)
        fresh = claim_next(self.db, SPEECH.id, expected=entry)
        assert fresh
        self.assertEqual(
            (fresh.task.processor_version, fresh.task.raw_data_id), ("0.3.0", new_raw)
        )
        self.assertEqual(fresh.delivery, (identity, new))
        token = proof(self.package)
        self.assertFalse(task_authorized(self.db, fresh, token))
        self.assertTrue(
            task_authorized(
                self.db, fresh, inspect_speech(self.package).execution_proof()
            )
        )
        self.assertTrue(finish(self.db, fresh, [self.row]))

    def test_expansion_blocked_even_with_recomputed_package_fingerprint(self) -> None:
        policy = access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        manifest = self.package / "package.toml"
        text = manifest.read_text()
        broader = text.replace(", unformatted = true", "")
        self.assertNotEqual(text, broader)
        manifest.write_text(broader)
        restamp(self.package, proof(self.package))
        with self.assertRaisesRegex(ValueError, "expanded"):
            upgrade_builtin(
                self.db, self.package, self.revision, expected_fingerprint=self.digest
            )
        self.assertEqual(lookup(self.db, 1, self.installation).revision, self.revision)
        self.assertEqual(access(self.db, 1, SPEECH), policy)
        self.assertEqual(executable_registrations(self.db), [])

    def test_legacy_speech_explicit_only_and_no_profile_switch(self) -> None:
        old = access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        resident = speech_package(self.base, "resident", resident=True)
        with self.assertRaisesRegex(ValueError, "profile"):
            upgrade_builtin(
                self.db,
                resident,
                self.revision,
                expected_fingerprint=inspect_speech(resident).fingerprint,
            )
        with self.assertRaises(ValueError):
            register_speech(self.db, self.package, expected_fingerprint=self.digest)
        self.assertEqual(access(self.db, 1, SPEECH), old)
        self.assertEqual(lookup(self.db, 1, self.installation).revision, self.revision)
        self.assertEqual(executable_registrations(self.db), [])

    def test_upgrade_cannot_grant_access_or_backfill_after_reenable(self) -> None:
        upgrade_builtin(
            self.db, self.package, self.revision, expected_fingerprint=self.digest
        )
        entry = lookup(self.db, 1, self.installation)
        self.assertFalse(entry.enabled)
        self.assertEqual(entry.granted_inputs, [])
        raw = self.upload()
        with self.assertRaises(ApiError) as error:
            request_run(
                self.db,
                1,
                raw,
                SPEECH.id,
                RunRequest(
                    request_id=uuid7(),
                    policy_revision=entry.policy_revision,
                    retry_processing_id=None,
                ),
            )
        self.assertEqual(error.exception.definition, DISABLED)
        on = access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        self.upload()
        active = claim_next(self.db, SPEECH.id)
        assert active
        off = access(
            self.db,
            1,
            SPEECH,
            Access(enabled=False, policy_revision=on.policy_revision),
        )
        self.upload()
        access(
            self.db,
            1,
            SPEECH,
            Access(enabled=True, policy_revision=off.policy_revision),
        )
        self.assertFalse(finish(self.db, active, [self.row]))
        self.assertEqual(task_by_id(self.db, 1, active.task.id).status, "cancelled")
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        fresh = self.upload()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        self.assertEqual(claim.task.raw_data_id, fresh)
