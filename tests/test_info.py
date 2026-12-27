import unittest
from uuid import UUID

from fastapi.testclient import TestClient

from src.eupho_core.config import AuthConfig
from src.eupho_core.server import create_app
from tests.support import DatabaseTest, app


class InfoTest(unittest.TestCase):
    def test_mock_info_without_authentication(self) -> None:
        with TestClient(app) as client:
            response = client.get("/info")
            self.assertEqual(response.status_code, 200)
            info = response.json()
            self.assertEqual(UUID(info["instance_id"]).version, 7)
            self.assertEqual(info["server_version"], app.version)
            self.assertEqual(info["api_versions"], ["dev0-2"])
            self.assertEqual(info["mode"], "mock")
            self.assertEqual(client.get("/info").json(), info)
            result = client.post("/api/dev0-2/auth/login", content=b"{")
            self.assertEqual(result.status_code, 503)
            self.assertTrue(result.json()["type"].endswith("/storage-not-configured"))


class NormalInfoTest(DatabaseTest):
    def test_normal_instance_and_size_limits(self) -> None:
        with TestClient(create_app(self.db, AuthConfig())) as client:
            info = client.get("/info").json()
            self.assertEqual(info["mode"], "normal")
            self.assertEqual(info["instance_id"], str(self.db.instance_id))
            self.assertNotIn("registration_enabled", info)
            for content in (b"x" * 20000, iter([b"x" * 10000] * 2)):
                result = client.post(
                    "/api/dev0-2/auth/login",
                    content=content,
                    headers={"content-type": "application/json"},
                )
                self.assertEqual(result.status_code, 413)
                self.assertTrue(result.json()["type"].endswith("/content-too-large"))
