import os
from dataclasses import replace
from pathlib import Path
from unittest import TestCase

from pydantic import SecretStr, TypeAdapter, ValidationError

from src.ear_core.common import Timestamp
from src.ear_core.config import AuthConfig, Config, StorageConfig
from src.ear_core.database import open_database
from tests.support import DatabaseTest, new_test_database


class DatabaseIdentityTest(DatabaseTest):
    def test_persistent_identity_and_directory_binding(self) -> None:
        self.assertEqual(self.db.instance_id.version, 7)
        self.assertEqual(open_database(self.storage, self.base), self.db)
        with self.assertRaisesRegex(ValueError, "空数据库"):
            open_database(self.storage, self.base, initialize=True)
        self.assertEqual(open_database(self.storage, self.base), self.db)
        other = StorageConfig(
            dsn=SecretStr(new_test_database(Path(os.environ["EAR_TEST_SOCKET"]))),
            directory="other",
        )
        second = open_database(other, self.base, initialize=True)
        self.assertNotEqual(second.instance_id, self.db.instance_id)
        self.assertNotEqual(second.cursor_key, self.db.cursor_key)
        switched = replace(self.db, dsn=second.dsn)
        with self.assertRaises(RuntimeError), switched.connect():
            self.fail("错配实例不得获得业务连接")
        mismatched = StorageConfig(dsn=other.dsn, directory=self.storage.directory)
        with self.assertRaises(ValueError):
            open_database(mismatched, self.base)


class SettingsTest(TestCase):
    def test_safe_defaults(self) -> None:
        self.assertFalse(AuthConfig().registration_enabled)
        self.assertEqual(AuthConfig().session_days, 90)
        self.assertNotIn(
            "private-value",
            repr(StorageConfig(dsn=SecretStr("private-value"), directory="data")),
        )
        with self.assertRaises(ValidationError):
            AuthConfig.model_validate({"registration_enabled": "false"})

    def test_config_and_nested_models_are_frozen(self) -> None:
        storage = StorageConfig(dsn=SecretStr("dbname=test"), directory="files")
        config = Config(storage=storage)
        for model, field, value in (
            (config, "storage", None),
            (config.server, "port", 9000),
            (config.auth, "registration_enabled", True),
            (config.storage, "directory", "other"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as error:
                    setattr(model, field, value)
                self.assertEqual(error.exception.errors()[0]["type"], "frozen_instance")

    def test_absolute_time(self) -> None:
        adapter = TypeAdapter(Timestamp)
        stamp = adapter.validate_python("2026-12-18T00:00:00+08:00")
        self.assertEqual(
            adapter.dump_python(stamp, mode="json"), "2026-12-17T16:00:00.000000Z"
        )
        for value in (
            0,
            "2026-12-18",
            "2026-12-18T00:00:00+00:60",
            "0001-01-01T00:00:00+01:00",
        ):
            with self.assertRaises(ValidationError):
                adapter.validate_python(value)
