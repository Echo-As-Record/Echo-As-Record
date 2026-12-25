"""离线撤下已有执行声明的转写安装；不加载任何声音程序。"""

from contextlib import redirect_stderr
from io import StringIO
from unittest.mock import patch
from uuid import uuid7

from psycopg.types.json import Json

from src.ear_core.auth import create_admin
from src.ear_core.http.errors import ApiError
from src.ear_core.modules.catalog import catalog, lookup
from src.ear_core.modules.installation import (
    fingerprint,
    main,
    register_processor,
    requirements,
    upgrade_builtin,
    withdraw,
)
from src.ear_core.processing.registry import SPEECH, executable_registrations
from src.ear_core.processing.tasks import STALE, Access, access, task_by_id
from src.ear_core.processing.worker import claim_next, finish, task_authorized
from tests.legacy_speech import execution, historical_row, speech_package
from tests.test_auth import PASSWORD
from tests.test_processing import LEGACY, RECORDS, install_v4_processor
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata


class SpeechWithdrawalTest(UploadCase):
    def upload(self) -> None:
        self.put(metadata(b"test"), b"test").raise_for_status()

    def test_original_switch_is_protected_until_explicit_migration(self) -> None:
        original = install_v4_processor(self.db, SPEECH.id)
        with self.assertRaises(ValueError):
            withdraw(self.db, *original)
        package = speech_package(self.base)
        migrated = upgrade_builtin(
            self.db, package, original[1], expected_fingerprint=fingerprint(package)
        )
        self.assertEqual(migrated[0], original[0])
        with self.assertRaisesRegex(ValueError, "revision changed"):
            withdraw(self.db, *original)
        self.assertEqual(lookup(self.db, 1, migrated[0]).revision, migrated[1])
        withdraw(self.db, *migrated)
        self.assertEqual(catalog(self.db, 1), [])

    def test_pre_package_binding_registration_can_be_withdrawn(self) -> None:
        # 模拟已登记的 0.2.0 快照，不开放旧包的重新登记入口。
        package = speech_package(self.base, resident=True)
        key = register_processor(
            self.db, package, expected_fingerprint=fingerprint(package)
        )
        definition = lookup(self.db, 1, key[0]).definition.model_dump(exclude_none=True)
        definition["version"] = "0.2.0"
        definition["processor"].pop("proof_binding")
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE module_installations SET definition=%s WHERE installation_id=%s",
                (Json(definition), key[0]),
            )
        (old,) = executable_registrations(self.db)
        self.assertIsNone(old.processor.spec.proof_binding)
        self.assertEqual(old.processor.version, "0.2.0")
        withdraw(self.db, *key)
        self.assertEqual(executable_registrations(self.db), [])
        self.assertNotIn(SPEECH.service, requirements(self.db))

    def test_withdraw_and_reinstall_do_not_inherit_access_or_execution(self) -> None:
        package = speech_package(self.base)
        key = register_processor(
            self.db, package, expected_fingerprint=fingerprint(package)
        )
        beta = create_admin(self.db, "second", PASSWORD)
        users = (1, beta.id)
        policies = {
            user: access(
                self.db, user, SPEECH, Access(enabled=True, policy_revision=None)
            )
            for user in users
        }
        self.upload()
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            withdraw(self.db, *key)
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        with self.assertRaisesRegex(ValueError, "pending processor tasks"):
            withdraw(self.db, *key)
        for user in users:
            self.assertEqual(access(self.db, user, SPEECH), policies[user])
        self.assertTrue(task_authorized(self.db, claim, execution(package)))
        self.assertTrue(finish(self.db, claim, [historical_row()]))
        history = task_by_id(self.db, 1, claim.task.id)

        def records():
            return (
                self.client.get(
                    RECORDS,
                    headers=self.headers,
                    params={"processing_id": str(claim.task.id)},
                )
                .raise_for_status()
                .json()["items"]
            )

        rows = records()
        self.assertEqual([r["content"] for r in rows], ["fixture"])
        withdraw(self.db, *key)
        self.assertEqual(self.client.get(LEGACY, headers=self.headers).status_code, 404)
        self.assertNotIn(SPEECH.service, requirements(self.db))
        self.assertEqual(task_by_id(self.db, 1, claim.task.id), history)
        self.assertEqual(records(), rows)
        self.upload()
        with self.assertRaisesRegex(ValueError, "already used"):
            register_processor(
                self.db, package, expected_fingerprint=fingerprint(package)
            )
        self.assertEqual(catalog(self.db, 1), [])
        new = speech_package(self.base)
        current = register_processor(
            self.db, new, expected_fingerprint=fingerprint(new)
        )
        self.assertNotEqual(key[0], current[0])
        self.assertNotEqual(key[1], current[1])
        for user in users:
            entry = lookup(self.db, user, current[0])
            self.assertFalse(entry.enabled)
            self.assertEqual(entry.granted_inputs, [])
            self.assertNotEqual(
                access(self.db, user, SPEECH).policy_revision,
                policies[user].policy_revision,
            )
            with self.assertRaises(ApiError) as error:
                access(self.db, user, SPEECH, policies[user])
            self.assertEqual(error.exception.definition, STALE)
        self.upload()
        off = access(self.db, 1, SPEECH)
        access(
            self.db,
            1,
            SPEECH,
            Access(enabled=True, policy_revision=off.policy_revision),
        )
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        self.upload()
        fresh = claim_next(self.db, SPEECH.id)
        assert fresh
        self.assertFalse(task_authorized(self.db, fresh, execution(package)))
        self.assertTrue(task_authorized(self.db, fresh, execution(new)))
        self.assertEqual(records(), rows)

    def test_cli_requires_explicit_confirmation_before_opening_database(self) -> None:
        argv = [
            "app_deploy.py",
            "withdraw",
            str(uuid7()),
            str(uuid7()),
            "--config",
            "unused.toml",
        ]
        with (
            patch("sys.argv", argv),
            redirect_stderr(StringIO()) as stderr,
            self.assertRaises(SystemExit) as exc,
        ):
            main()
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("--confirm-all-users", stderr.getvalue())
