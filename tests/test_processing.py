"""公开 dev0-2 路由 + 真实收件及任务表，在线绑定由测试显式控制。"""

from io import BytesIO
from unittest.mock import Mock
from uuid import UUID, uuid7

from fastapi.testclient import TestClient

from src.ear_core.config import AuthConfig
from src.ear_core.processing.consents import admit_processor
from src.ear_core.processing.live_tasks import Attempt, LiveRun, schedule
from src.ear_core.processing.outcomes import complete
from src.ear_core.processing.runtime import ProcessorRuntime
from src.ear_core.raw_data.storage import save
from src.ear_core.server import create_app
from src.tenon_rpc import Frame
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer
from tests.test_live_outcomes import ROW, current
from tests.test_live_tasks import NAME, process, raw
from tests.test_raw_api import ROOT, SAMPLE, UploadCase

MODULES = "/api/dev0-2/modules"
MINE = "/api/dev0-2/users/me/module-grants"
RECORDS = "/api/dev0-2/records"
PROCESSING = "/api/dev0-2/processing"


class ProcessingTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.item = process()
        admit_processor(self.db, self.item, current)
        self.live = True
        self.run1 = LiveRun.start(self.item, lambda: self.live)
        runtime = Mock(spec=ProcessorRuntime)
        runtime.snapshot.side_effect = lambda: {NAME: self.item} if self.live else {}

        def lookup(name: str):
            return (self.item, self.run1) if name == NAME and self.live else None

        runtime.lookup.side_effect = lookup
        runtime.on_upload.side_effect = lambda: schedule(
            [self.run1] if self.live else []
        )
        self.client = self.enterContext(
            TestClient(
                create_app(
                    self.db, AuthConfig(registration_enabled=True), runtime=runtime
                )
            )
        )
        self.history = (
            f"{PROCESSING}?raw_data_id={self.data['id']}&processor={NAME}&limit=1"
        )

    def approve(self) -> str:
        (entry,) = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        return (
            self.client.put(
                f"{MINE}/{NAME}",
                headers=self.headers,
                json={
                    "base_policy_revision": entry["policy_revision"],
                    "confirm_inputs": True,
                },
            )
            .raise_for_status()
            .json()["policy_revision"]
        )

    def revoke(self) -> None:
        (grant,) = (
            self.client.get(MINE, headers=self.headers)
            .raise_for_status()
            .json()["grants"]
        )
        self.assertEqual(
            self.client.delete(
                f"{MINE}/{NAME}",
                headers=self.headers,
                params={"base_policy_revision": grant["policy_revision"]},
            ).status_code,
            204,
        )

    def claim(self) -> Attempt:
        attempt = self.run1.claim(self.db)
        assert attempt is not None
        return attempt

    def publish(self, attempt: Attempt, *rows: Frame) -> bool:
        return complete(
            self.db, self.run1, attempt, list(rows), verified=True, current=current
        )

    def test_manual_run_keeps_edits_and_request_identity(self) -> None:
        self.put(self.data).raise_for_status()
        approved = self.approve()
        self.assertEqual(self.put(self.data).status_code, 200)
        self.assertEqual(
            self.client.get(self.history, headers=self.headers).json(),
            {"items": [], "next_cursor": None},
        )
        self.assertIsNone(self.run1.claim(self.db))

        def request(key: str) -> Frame:
            return (
                self.client.post(
                    PROCESSING,
                    headers=self.headers,
                    json={
                        "processor": NAME,
                        "raw_data_id": self.data["id"],
                        "request_id": key,
                        "policy_revision": approved,
                        "retry_processing_id": None,
                    },
                )
                .raise_for_status()
                .json()
            )

        key = str(uuid7())
        task = request(key)
        self.assertEqual(request(key), task)
        self.assertTrue(self.publish(self.claim(), ROW, ROW | {"content": "第二项"}))
        result = request(key)
        self.assertEqual(
            (result["status"], result["result_count"], result["attempts"]),
            ("succeeded", 2, 1),
        )
        records = (
            self.client.get(
                RECORDS, params={"processing_id": task["id"]}, headers=self.headers
            )
            .raise_for_status()
            .json()["items"]
        )
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(
                (record["user_id"], record["producer"], record["raw_data_id"]),
                (1, NAME, self.data["id"]),
            )
        first = records[0]
        edited = (
            self.client.patch(
                f"{RECORDS}/{first['id']}",
                headers=self.headers,
                params={"base_revision": first["revision"]},
                json={"content": "保留手改"},
            )
            .raise_for_status()
            .json()
        )
        new = request(str(uuid7()))
        self.assertNotEqual(task["id"], new["id"])
        self.assertTrue(self.publish(self.claim(), ROW))
        self.live = False
        self.run1.retire(self.db)
        self.revoke()
        self.assertIn(
            edited,
            self.client.get(
                RECORDS, headers=self.headers, params={"processing_id": task["id"]}
            ).json()["items"],
        )
        self.assertEqual(
            self.client.get(self.history, headers=self.headers).json()["items"][0][
                "id"
            ],
            new["id"],
        )

    def test_revocation_cannot_reattach_old_attempt_after_grant(self) -> None:
        self.approve()
        self.put(self.data).raise_for_status()
        pending = self.claim()
        self.revoke()
        self.approve()
        self.assertFalse(self.publish(pending, ROW))
        self.assertEqual(
            self.client.get(self.history, headers=self.headers).json()["items"][0][
                "status"
            ],
            "cancelled",
        )
        self.assertIsNone(self.run1.claim(self.db))

    def test_no_cross_account_or_source_substitution(self) -> None:
        self.approve()
        self.put(self.data).raise_for_status()
        claim = self.claim()
        beta = ACCOUNT | {"username": "beta"}
        self.client.post(REGISTER, json=beta).raise_for_status()
        auth = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | beta)
            .raise_for_status()
            .json()["access_token"]
        )
        second = raw()
        save(self.db, 2, second, BytesIO(SAMPLE), on_create=schedule([self.run1]))
        self.assertIsNone(self.run1.claim(self.db))
        self.assertEqual(self.client.get(self.history, headers=auth).status_code, 404)
        self.assertEqual(
            self.client.get(f"{ROOT}/{second.id}", headers=self.headers).status_code,
            404,
        )
        self.assertEqual(UUID(str(self.data["id"])), claim.task.raw_data_id)
        for bad in [
            ROW | {"user_id": 2},
            ROW | {"raw_data_id": str(second.id)},
            ROW | {"type": "base"},
            ROW | {"evidence": "inferred"},
        ]:
            with self.assertRaises(ValueError):
                self.publish(claim, ROW, bad)
        self.assertTrue(self.publish(claim, ROW))
        for headers, n in [(self.headers, 1), (auth, 0)]:
            rows = self.client.get(
                RECORDS, headers=headers, params={"processing_id": str(claim.task.id)}
            ).json()["items"]
            self.assertEqual(len(rows), n)
