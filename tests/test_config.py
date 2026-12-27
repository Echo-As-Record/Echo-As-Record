"""Tenon 配置只读快照、首次启动门槛与存储故障边界。"""

import os
import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.eupho_core.cluster import Cluster
from src.eupho_core.config import Config


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.resources: dict[str, object] = {}
        for name in ("cache", "data", "runtime"):
            path = root / name
            path.mkdir(mode=0o700)
            self.resources[name] = str(path)
        self.data = root / "data"
        self.enterContext(
            patch.dict(os.environ, TENON_MODULE_CACHE=str(root / "cache"))
        )

    def test_example_and_static_snapshot(self) -> None:
        text = (
            Path(__file__).resolve().parents[1] / "deploy/config.example.toml"
        ).read_text()
        settings = tomllib.loads(text)
        defaults = Config.for_start(settings, fresh=False)
        self.assertEqual(defaults.server.host, "127.0.0.1")
        self.assertEqual(defaults.server.port, 8001)
        self.assertFalse(defaults.server.legacy_data_api)
        with self.assertRaisesRegex(ValueError, "initial_admin"):
            Config.for_start(settings, fresh=True)
        config = Config.for_start(
            {
                "server": {"port": 9000, "legacy_data_api": True},
                "initial_admin": {"username": "owner", "password": "private-value"},
            },
            fresh=True,
        )
        self.assertEqual(config.server.port, 9000)
        self.assertTrue(config.server.legacy_data_api)
        self.assertNotIn("private-value", repr(config))
        self.assertEqual(
            Config.for_start({"initial_admin": {"stale": True}}, fresh=False), defaults
        )

    def test_reject_legacy_dynamic_and_invalid_values(self) -> None:
        for name, value in (
            ("config_path", "/tmp/other"),
            ("storage", {"dsn": "private-value"}),
            ("auth", {"session_days": 30}),
            ("server", {"host": "0.0.0.0"}),
            ("server", {"prot": 80}),
            ("server", {"port": True}),
            ("server", {"port": 0}),
            ("server", {"port": 65536}),
            ("server", {"port": "private-value"}),
            ("server", {"legacy_data_api": 1}),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError) as error:
                Config.for_start({name: value}, fresh=False)
            self.assertNotIn("private-value", str(error.exception))

    def test_preflight_before_persistent_write(self) -> None:
        for admin in (
            None,
            {},
            {"username": "!", "password": "private-value"},
            {"username": "owner", "password": "short"},
            {"username": "owner"},
        ):
            with (
                self.subTest(admin=bool(admin)),
                patch("src.eupho_core.cluster.prepare_postgres") as prepare,
            ):
                cluster = Cluster(self.resources)
                with (
                    self.assertRaises(ValueError) as error,
                    cluster.open({"initial_admin": admin}),
                ):
                    self.fail("缺少合法初始管理员仍打开了实例")
                self.assertNotIn("private-value", str(error.exception))
                self.assertEqual(list(self.data.iterdir()), [])
                prepare.assert_not_called()

    def test_missing_or_partial_data_is_not_empty(self) -> None:
        marker = self.data / ".unrelated"
        marker.write_bytes(b"unchanged")
        with self.assertRaises(ValueError), Cluster(self.resources).open({}):
            self.fail("不应打开不明实例")
        self.assertEqual(marker.read_bytes(), b"unchanged")
        self.assertEqual(list(self.data.iterdir()), [marker])
        with self.assertRaises(ValueError):
            Cluster(self.resources | {"data": str(self.data / "missing")})
        with self.assertRaises(ValueError):
            Cluster(self.resources | {"runtime": str(self.data)})
