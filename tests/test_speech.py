"""冻结的 v4 声音身份：平台只验证声明和交付绑定，不解释私有配置。"""

from src.ear_core.modules.installation import fingerprint, register_speech
from src.ear_core.processing.registry import executable_registrations
from src.ear_core.processing.tasks import SPEECH, Access, access
from src.ear_core.processing.worker import claim_next, task_authorized
from src.ear_core.records.storage import register_format
from tests.legacy_speech import FORMAT, execution, schema, speech_package
from tests.test_processor_delivery import proof, restamp
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata


class SpeechRegistrationTests(UploadCase):
    def test_new_private_file_is_covered_even_when_layout_is_unknown(self) -> None:
        pkg = speech_package(self.base)
        approved = fingerprint(pkg)
        (pkg / "private.settings").write_text("synthetic")
        with self.assertRaisesRegex(ValueError, "package changed after staging"):
            register_speech(self.db, pkg, expected_fingerprint=approved)
        restamp(pkg, proof(pkg))
        with self.assertRaisesRegex(ValueError, "approved fingerprint mismatch"):
            register_speech(self.db, pkg, expected_fingerprint=approved)

    def test_check_and_register_are_bound_even_after_recomputing_the_stamp(
        self,
    ) -> None:
        pkg = speech_package(self.base)
        approved = fingerprint(pkg)
        original = execution(pkg)
        register_speech(self.db, pkg, expected_fingerprint=approved)
        access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        self.put(metadata(b"x"), b"x").raise_for_status()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        entry = pkg / "run"
        entry.write_bytes(entry.read_bytes() + b"# replaced\n")
        restamp(pkg, proof(pkg))
        self.assertNotEqual(fingerprint(pkg), approved)
        self.assertFalse(task_authorized(self.db, claim, execution(pkg)))
        with self.assertRaisesRegex(ValueError, "approved fingerprint mismatch"):
            register_speech(self.db, pkg, expected_fingerprint=approved)
        self.assertTrue(task_authorized(self.db, claim, original))

    def test_format_conflict_rolls_back_installation(self) -> None:
        pkg = speech_package(self.base)
        with self.db.connect() as conn:
            register_format(conn, FORMAT, schema(), "other")
        with self.assertRaises(ValueError):
            register_speech(self.db, pkg, expected_fingerprint=fingerprint(pkg))
        with self.db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT id FROM module_installations WHERE id=%s", (SPEECH.id,)
                ).fetchone()
            )

    def test_distinct_processor_access_and_package_proof(self) -> None:
        from src.ear_core.modules.catalog import change_access, lookup
        from src.ear_core.modules.installation import register_processor
        from src.ear_core.modules.models import AccessChange
        from tests.test_processor_delivery import staged

        other, _ = register_processor(self.db, staged(self.base))
        change_access(
            self.db,
            1,
            other,
            AccessChange(
                enabled=True,
                base_policy_revision=lookup(self.db, 1, other).policy_revision,
                granted_permissions=[],
            ),
        )
        pkg = speech_package(self.base)
        self.assertEqual(
            register_speech(self.db, pkg, expected_fingerprint=fingerprint(pkg)),
            register_speech(self.db, pkg, expected_fingerprint=fingerprint(pkg)),
        )
        (processor,) = (
            r.processor
            for r in executable_registrations(self.db)
            if r.processor.id == SPEECH.id
        )
        self.assertEqual(
            (processor.version, processor.spec.version, processor.spec.task_protocol),
            ("0.3.0", "2.0", "1.0"),
        )
        self.assertEqual(processor.spec.context_fields, ["device_capture"])
        self.assertFalse(access(self.db, 1, processor).enabled)
        self.put(metadata(b"a"), b"a").raise_for_status()
        self.assertIsNone(claim_next(self.db, processor.id))
        access(self.db, 1, processor, Access(enabled=True, policy_revision=None))
        self.put(metadata(b"b"), b"b").raise_for_status()
        claim = claim_next(self.db, processor.id)
        assert claim
        self.assertTrue(task_authorized(self.db, claim, execution(pkg)))
        self.assertFalse(task_authorized(self.db, claim, proof(pkg)))
        self.assertTrue(lookup(self.db, 1, other).enabled)
