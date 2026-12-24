"""授权分区及旧模式兼容性：不启动真实转写模块。"""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import MagicMock
from uuid import uuid7

from src.ear_core.modules.installation import (
    fingerprint,
    package_proof,
    register_speech,
)
from src.ear_core.processing.context import reuse_scope
from src.ear_core.processing.tasks import SPEECH, Access, Task, access
from src.ear_core.processing.worker import Claim, claim_next, task_authorized
from tests.legacy_speech import execution, speech_package
from tests.test_processor_delivery import proof
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata


class PartitionTests(TestCase):
    def test_scope_is_an_ephemeral_comparison_key_not_the_claim(self) -> None:
        claim = Claim(1, MagicMock(spec=Task), uuid7(), uuid7(), (uuid7(), uuid7()))
        scope = reuse_scope(claim, "a", "i")
        self.assertEqual(scope, reuse_scope(replace(claim, claim_id=uuid7()), "a", "i"))
        for changed in [
            replace(claim, user_id=2),
            replace(claim, policy_revision=uuid7()),
            replace(claim, delivery=(uuid7(), claim.delivery[1])),
            replace(claim, delivery=(claim.delivery[0], uuid7())),
        ]:
            self.assertNotEqual(scope, reuse_scope(changed, "a", "i"))
        self.assertNotEqual(scope, reuse_scope(claim, "b", "i"))
        self.assertNotEqual(scope, reuse_scope(claim, "a", "j"))


class ResidentRegistration(UploadCase):
    def test_resident_identity_not_interchangeable_with_one_shot(self) -> None:
        pkg = speech_package(self.base, resident=True)
        register_speech(self.db, pkg, expected_fingerprint=fingerprint(pkg))
        access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        self.put(metadata(b"q"), b"q").raise_for_status()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        cold = speech_package(self.base)
        self.assertTrue(task_authorized(self.db, claim, execution(pkg)))
        self.assertFalse(task_authorized(self.db, claim, proof(pkg)))
        self.assertFalse(
            task_authorized(
                self.db, claim, package_proof(proof(pkg), fingerprint(cold))
            )
        )
