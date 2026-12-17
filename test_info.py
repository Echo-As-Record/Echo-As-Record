import unittest
from uuid import UUID

from fastapi.testclient import TestClient

from main import app


class InfoTest(unittest.TestCase):
    def test_mock_info_without_authentication(self) -> None:
        with TestClient(app) as client:
            response = client.get("/info")
            self.assertEqual(response.status_code, 200)
            info = response.json()
            self.assertEqual(UUID(info["instance_id"]).version, 7)
            self.assertEqual(info["server_version"], app.version)
            self.assertEqual(info["api_versions"], ["dev0-1"])
            self.assertEqual(info["mode"], "mock")
            self.assertEqual(client.get("/info").json(), info)
