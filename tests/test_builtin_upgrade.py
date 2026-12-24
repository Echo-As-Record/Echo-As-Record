"""v4 身份原地切换：管理员审核、无在途工作、保存历史、用户授权不扩大。"""

import json
from uuid import UUID, uuid7

from psycopg.types.json import Json

from modules.conversation.conversation_processor import extract
from modules.speech.speech_contract import execution_proof
from src.ear_core.auth import create_admin
from src.ear_core.http.errors import ApiError
from src.ear_core.modules.catalog import lookup
from src.ear_core.modules.installation import (
    fingerprint,
    register_processor,
    register_speech,
    requirements,
    upgrade_builtin,
)
from src.ear_core.processing.registry import (
    CONVERSATION,
    SPEECH,
    executable_registrations,
)
from src.ear_core.processing.tasks import (
    Access,
    RunRequest,
    access,
    request_run,
    task_by_id,
)
from src.ear_core.processing.worker import claim_next, finish, task_authorized
from tests.test_auth import PASSWORD
from tests.test_processing import MODULES, RECORDS, conversation
from tests.test_processor_delivery import proof
from tests.test_raw_api import UploadCase, capture
from tests.test_streams import metadata, speech_package
from tools.tenon_packages import build


class BuiltinUpgradeTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        build(self.base / "packages")
        self.package = self.base / "packages" / "conversation"
        (row,) = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        self.installation = UUID(row["installation_id"])
        self.revision = UUID(row["app_revision"])
        self.payload = conversation("user")

    def upload(self) -> UUID:
        item = capture(self.payload) | {
            "type": "agent_conversation",
            "format": "demo.conversation.v1",
            "media_type": "application/json",
        }
        self.put(item, self.payload).raise_for_status()
        return UUID(str(item["id"]))

    def test_upgrade_requires_exact_admin_revision_and_no_active_tasks(self) -> None:
        self.assertEqual(executable_registrations(self.db), [])
        self.assertNotIn("demo.processor", requirements(self.db))
        with self.assertRaises(ValueError):
            register_processor(self.db, self.package, self.revision)
        with self.assertRaisesRegex(ValueError, "expected delivery changed"):
            upgrade_builtin(self.db, self.package, uuid7())
        old = access(
            self.db, 1, CONVERSATION, Access(enabled=True, policy_revision=None)
        )
        raw = self.upload()
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            upgrade_builtin(self.db, self.package, self.revision)
        first = claim_next(self.db, CONVERSATION.id)
        assert first and old.policy_revision
        self.assertEqual(first.task.processor_version, "0.1.0")
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            upgrade_builtin(self.db, self.package, self.revision)
        self.assertEqual(access(self.db, 1, CONVERSATION), old)
        self.assertTrue(finish(self.db, first, extract(self.payload)))
        old_result = task_by_id(self.db, 1, first.task.id)
        rows = self.client.get(
            RECORDS, headers=self.headers, params={"processing_id": str(first.task.id)}
        ).json()["items"]
        self.assertEqual(len(rows), 1)
        before = lookup(self.db, 1, self.installation)
        beta = create_admin(self.db, "other", PASSWORD)
        off = access(
            self.db, beta.id, CONVERSATION, Access(enabled=False, policy_revision=None)
        )
        identity, new = upgrade_builtin(self.db, self.package, self.revision)
        self.assertEqual(identity, self.installation)
        self.assertNotEqual(new, self.revision)
        self.assertEqual(register_processor(self.db, self.package), (identity, new))
        with self.assertRaises(ValueError):
            upgrade_builtin(self.db, self.package, self.revision)
        after = lookup(self.db, 1, self.installation)
        self.assertEqual(before.granted_inputs, after.granted_inputs)
        self.assertNotEqual(after.policy_revision, before.policy_revision)
        self.assertTrue(after.enabled)
        self.assertFalse(after.input_confirmation_required)
        self.assertFalse(lookup(self.db, beta.id, self.installation).enabled)
        self.assertNotEqual(
            off.policy_revision, access(self.db, beta.id, CONVERSATION).policy_revision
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
            with self.assertRaises(ApiError):
                request_run(
                    self.db,
                    1,
                    raw,
                    CONVERSATION.id,
                    RunRequest(
                        request_id=uuid7(),
                        policy_revision=rev,
                        retry_processing_id=None,
                    ),
                )
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        new_raw = self.upload()
        (entry,) = executable_registrations(self.db)
        fresh = claim_next(self.db, CONVERSATION.id, expected=entry)
        assert fresh
        self.assertEqual(
            (fresh.task.processor_version, fresh.task.raw_data_id), ("0.2.0", new_raw)
        )
        self.assertTrue(task_authorized(self.db, fresh, proof(self.package)))
        self.assertTrue(finish(self.db, fresh, extract(self.payload)))

    def test_expansion_blocked_even_with_recomputed_package_fingerprint(self) -> None:
        policy = access(
            self.db, 1, CONVERSATION, Access(enabled=True, policy_revision=None)
        )
        manifest = self.package / "package.toml"
        text = manifest.read_text()
        broader = text.replace(', formats = ["demo.conversation.v1"]', "")
        self.assertNotEqual(text, broader)
        manifest.write_text(broader)
        stamp = self.package / "ear-delivery.json"
        stamp.write_text(
            json.dumps(
                {"proof": proof(self.package), "fingerprint": fingerprint(self.package)}
            )
        )
        with self.assertRaisesRegex(ValueError, "expanded"):
            upgrade_builtin(self.db, self.package, self.revision)
        self.assertEqual(lookup(self.db, 1, self.installation).revision, self.revision)
        self.assertEqual(access(self.db, 1, CONVERSATION), policy)
        self.assertEqual(executable_registrations(self.db), [])

    def test_legacy_speech_explicit_only_and_no_profile_switch(self) -> None:
        identity, rev = uuid7(), uuid7()
        old_definition = {
            "id": SPEECH.id,
            "role": "processor",
            "version": SPEECH.version,
            "name": "测试替身（非识别）",
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO module_installations(id,installation_id,app_revision,definition,pages) VALUES (%s,%s,%s,%s,'{}')",
                (SPEECH.id, identity, rev, Json(old_definition)),
            )
        old = access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        pkg = speech_package(self.base)
        resident = speech_package(self.base, "resident", resident=True)
        with self.assertRaisesRegex(ValueError, "profile"):
            upgrade_builtin(self.db, resident, rev)
        with self.assertRaises(ValueError):
            register_speech(self.db, pkg)
        self.assertEqual(access(self.db, 1, SPEECH), old)
        installation, new = upgrade_builtin(self.db, pkg, rev)
        self.assertEqual(installation, identity)
        self.assertNotEqual(new, rev)
        self.assertTrue(access(self.db, 1, SPEECH).enabled)
        self.assertNotEqual(
            access(self.db, 1, SPEECH).policy_revision, old.policy_revision
        )
        self.assertIn('service = "demo.speech"', requirements(self.db))
        self.put(metadata(b"sample"), b"sample").raise_for_status()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        self.assertFalse(task_authorized(self.db, claim, proof(pkg)))
        peer = json.loads((pkg / "peer.json").read_bytes())
        self.assertTrue(
            task_authorized(self.db, claim, execution_proof(proof(pkg), peer))
        )
        self.assertEqual(claim.delivery, (identity, new))
