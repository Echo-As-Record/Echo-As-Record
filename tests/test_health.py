import unittest

from fastapi.testclient import TestClient

from src.eupho_core.server import app


class HealthTest(unittest.TestCase):
    def test_live(self):
        with TestClient(app) as client:
            response = client.get("/health/live")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
