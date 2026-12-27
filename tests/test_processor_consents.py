"""独立 dev0-2 路由演练。测试库不再装配旧版模块 API 或旧队列消费。"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event
from time import monotonic, sleep
from unittest.mock import Mock, patch
from uuid import uuid7

from fastapi.testclient import TestClient
from httpx2 import Response
from tenon_sdk import Binding

from src.eupho_core.auth import build_auth_router
from src.eupho_core.config import AuthConfig
from src.eupho_core.http.errors import ApiError, EuphoAPI, register_error_handlers
from src.eupho_core.processing import consents
from src.eupho_core.processing.capabilities import DescribedProcessor, parse_description
from src.eupho_core.processing.consents import admit_processor, consent_router
from src.eupho_core.processing.live_tasks import LiveRun, schedule
from src.eupho_core.raw_data.storage import save
from src.tenon_rpc import Frame
from tests.candidates import complete
from tests.support import DatabaseTest
from tests.test_auth import ACCOUNT, CREDENTIALS, bearer
from tests.test_live_tasks import raw
from tests.test_raw_api import SAMPLE

PREFIX = "/api/dev0-2"
MODULES = PREFIX + "/modules"
MINE = PREFIX + "/users/me/module-grants"
ID = "lab.example.main"


def item(binding: str, *kinds: str) -> DescribedProcessor:
    return DescribedProcessor(
        Binding(binding, ID, "2.0", "2.0.1", "合成示例"),
        parse_description(
            {
                "inputs": [{"type": kind} for kind in kinds],
                "outputs": [{"type": "reading", "evidence": "computed"}],
                "formats": [],
            }
        ),
    )


class ProcessorConsentTest(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.online = {ID: item("original", "imu")}
        self.admitted = Mock(side_effect=lambda: self.online.copy())
        app = EuphoAPI()
        register_error_handlers(app)
        app.state.database = self.db
        app.include_router(
            build_auth_router(AuthConfig(registration_enabled=True)), prefix=PREFIX
        )
        app.include_router(consent_router(self.admitted), prefix=PREFIX)
        self.client = self.enterContext(TestClient(app))
        self.headers = self.register("alice")

    def register(self, username: str) -> dict[str, str]:
        self.client.post(
            PREFIX + "/auth/register", json=ACCOUNT | {"username": username}
        ).raise_for_status()
        result = (
            self.client.post(
                PREFIX + "/auth/login", json=CREDENTIALS | {"username": username}
            )
            .raise_for_status()
            .json()
        )
        return bearer(result["access_token"])

    def directory(self) -> list[Frame]:
        response = self.client.get(MODULES, headers=self.headers).raise_for_status()
        self.assertNotIn("installation_id", response.text)
        self.assertNotIn("original", response.text)
        return response.json()["modules"]

    def mine(self) -> list[Frame]:
        return (
            self.client.get(MINE, headers=self.headers)
            .raise_for_status()
            .json()["grants"]
        )

    def approve(self, entry: Frame, **fields: object) -> Response:
        body = {
            "confirm_inputs": True,
            "base_policy_revision": entry["policy_revision"],
        } | fields
        return self.client.put(f"{MINE}/{ID}", headers=self.headers, json=body)

    def revoke(self, entry: Frame) -> Response:
        return self.client.delete(
            f"{MINE}/{ID}",
            headers=self.headers,
            params={"base_policy_revision": entry["policy_revision"]},
        )

    def test_offline_only_revocation_and_no_old_form_replay(self) -> None:
        (first,) = self.directory()
        self.assertTrue(first["input_confirmation_required"])
        self.assertEqual(self.mine(), [])
        approved = self.approve(first).raise_for_status().json()
        (mine,) = self.mine()
        self.assertNotEqual(approved["policy_revision"], mine["policy_revision"])
        self.assertEqual(self.revoke(approved).status_code, 409)
        self.online.clear()
        self.assertEqual(self.directory(), [])
        self.assertEqual(self.mine(), [mine])
        self.assertEqual(self.approve(approved).status_code, 503)
        self.admitted.side_effect = AssertionError("离线撤权不能依赖发现目录")
        self.assertEqual(self.revoke(mine).status_code, 204)
        self.assertEqual(self.revoke(mine).status_code, 404)
        self.assertEqual(self.mine(), [])
        self.admitted.side_effect = lambda: self.online.copy()
        self.online[ID] = item("original", "imu")
        self.assertEqual(self.approve(first).status_code, 409)
        self.assertEqual(self.directory()[0]["granted_inputs"], [])

    def test_reinstall_expansion_and_stale_revocation(self) -> None:
        initial = self.approve(self.directory()[0]).raise_for_status().json()
        old = self.mine()[0]
        self.online[ID] = item("replacement", "imu", "audio")
        current = self.directory()[0]
        self.assertEqual([i["type"] for i in current["granted_inputs"]], ["imu"])
        self.assertTrue(current["input_confirmation_required"])
        self.assertEqual(self.approve(initial).status_code, 409)
        self.assertEqual(self.approve(old).status_code, 409)
        self.assertEqual(self.mine(), [old])
        updated = self.approve(current).raise_for_status().json()
        self.assertFalse(updated["input_confirmation_required"])
        self.assertEqual(self.revoke(old).status_code, 409)
        self.assertEqual(self.revoke(self.mine()[0]).status_code, 204)

    def test_isolated_accounts_and_explicit_approval_only(self) -> None:
        self.assertEqual(self.client.get(MINE).status_code, 401)
        self.assertEqual(self.client.get(MODULES).status_code, 401)
        first = self.directory()[0]
        invalid: list[Frame] = [
            {"confirm_inputs": 1},
            {"confirm_inputs": False},
            {"inputs": []},
            {"role": "app"},
            {"user_id": 1},
        ]
        for fields in invalid:
            self.assertEqual(self.approve(first, **fields).status_code, 422)
        self.assertEqual(self.mine(), [])
        self.approve(first).raise_for_status()
        mine = self.mine()[0]
        self.headers = self.register("beta")
        self.assertEqual(self.approve(first).status_code, 409)
        self.assertEqual(self.mine(), [])
        self.assertEqual(self.revoke(mine).status_code, 404)
        self.approve(self.directory()[0]).raise_for_status()
        self.assertEqual(self.revoke(mine).status_code, 409)

    def test_reducing_then_restoring_declaration_requires_new_confirmation(
        self,
    ) -> None:
        self.online[ID] = item("wide", "audio", "imu")
        self.approve(self.directory()[0]).raise_for_status()
        original = self.mine()[0]
        narrow = item("narrow", "imu")
        with self.assertRaises(ApiError):
            admit_processor(self.db, narrow, lambda: False)
        self.assertEqual(self.mine(), [original])
        admit_processor(self.db, narrow, lambda: True)
        self.online[ID] = item("back", "audio", "imu")
        admit_processor(self.db, self.online[ID], lambda: True)
        self.assertEqual([i["type"] for i in self.mine()[0]["granted_inputs"]], ["imu"])
        self.assertTrue(self.directory()[0]["input_confirmation_required"])
        self.assertEqual(self.revoke(original).status_code, 409)

    def test_revocation_cancels_only_unclaimed_attempts(
        self,
    ) -> None:
        self.approve(self.directory()[0]).raise_for_status()
        with self.db.connect() as conn:
            for status in ["running", "queued", "succeeded"]:
                conn.execute(
                    """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id,status,claim_id,lease_until,result_count)
                  SELECT user_id,%s,%s,processor,'2.0.1',policy_revision,%s,%s,%s,CASE WHEN %s THEN now() END,%s
                  FROM processor_access WHERE processor=%s""",
                    (
                        uuid7(),
                        uuid7(),
                        uuid7(),
                        status,
                        uuid7() if status == "running" else None,
                        status == "running",
                        2 if status == "succeeded" else None,
                        ID,
                    ),
                )
        self.online.clear()
        self.assertEqual(self.revoke(self.mine()[0]).status_code, 204)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT status,claim_id,result_count FROM processing_tasks ORDER BY status"
            ).fetchall()
        self.assertEqual(
            [r["status"] for r in rows], ["cancelled", "running", "succeeded"]
        )
        self.assertEqual(
            [r["claim_id"] is not None for r in rows], [False, True, False]
        )
        self.assertEqual(rows[-1]["result_count"], 2)

    def test_legacy_app_cannot_be_taken_over_by_same_id(self) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO module_roles(module_id,role) VALUES (%s,'app')", (ID,)
            )
        with self.assertRaisesRegex(ValueError, "conflicting module role"):
            admit_processor(self.db, self.online[ID], lambda: True)
        self.assertEqual(self.mine(), [])

    def test_reconfirming_identical_inputs_does_not_change_policy(self) -> None:
        original = self.approve(self.directory()[0]).raise_for_status().json()
        old = self.mine()
        self.assertEqual(self.approve(original).raise_for_status().json(), original)
        self.assertEqual(self.mine(), old)

    def test_two_first_writers_only_one_can_commit(self) -> None:
        first = self.directory()[0]
        start = Barrier(2, timeout=5)

        def writer(_: int) -> int:
            start.wait()
            return self.approve(first).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(writer, [0, 1])), [200, 409])
        self.assertEqual(len(self.mine()), 1)

    def test_binding_lost_before_commit_rolls_back(self) -> None:
        first = self.directory()[0]
        self.admitted.side_effect = [self.online, self.online, {}]
        self.assertEqual(self.approve(first).status_code, 409)
        self.assertEqual(self.mine(), [])

    def test_first_approval_and_narrower_admission_serialize_before_row_exists(
        self,
    ) -> None:
        self.online[ID] = item("wide", "imu", "audio")
        first = self.directory()[0]
        submitted = Event()
        release = Event()
        original = consents.check_on_loop

        def intercept(check: Callable[[], bool]) -> Callable[[], bool]:
            current = original(check)

            def before_commit() -> bool:
                ok = current()
                if submitted.is_set():
                    return ok
                submitted.set()
                if not release.wait(4):
                    raise AssertionError("first approval stalled")
                return ok

            return before_commit

        with (
            patch.object(consents, "check_on_loop", intercept),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            change = pool.submit(self.approve, first)
            try:
                self.assertTrue(submitted.wait(3))
                narrowed = pool.submit(
                    admit_processor, self.db, item("narrow", "imu"), lambda: True
                )
                end = monotonic() + 1
                with self.db.connect() as conn:
                    while not conn.execute("""SELECT 1 FROM pg_locks WHERE locktype='advisory'
                        AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) AND NOT granted""").fetchone():
                        self.assertLess(monotonic(), end)
                        sleep(0.01)
            finally:
                release.set()
            change.result().raise_for_status()
            narrowed.result()
        self.assertEqual(
            [rule["type"] for rule in self.mine()[0]["granted_inputs"]], ["imu"]
        )

    def test_revoke_does_not_wait_on_running_publication(
        self,
    ) -> None:
        self.approve(self.directory()[0]).raise_for_status()
        grant = self.mine()[0]
        run = LiveRun.start(self.online[ID], lambda: True)
        save(self.db, 1, raw(), BytesIO(SAMPLE), on_create=schedule([run]))
        attempt = run.claim(self.db)
        assert attempt is not None
        row: Frame = {
            "started_at": "2026-12-17T10:00:00Z",
            "ended_at": None,
            "type": "reading",
            "evidence": "computed",
            "content": "合成结果",
        }
        locked = Event()
        release = Event()
        checks = 0

        def gate() -> bool:
            nonlocal checks
            checks += 1
            if checks == 2:  # 已锁本次执行、尚未为结果行检查用户外键
                locked.set()
                if not release.wait(6):
                    raise AssertionError("publication stalled")
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            publication = pool.submit(
                complete, self.db, run, attempt, [row], verified=True, current=gate
            )
            try:
                self.assertTrue(locked.wait(3))
                revoke = pool.submit(self.revoke, grant)
                self.assertEqual(revoke.result(timeout=3).status_code, 204)
                self.assertFalse(publication.done())
            finally:
                release.set()
            self.assertTrue(publication.result())
            self.assertEqual(revoke.result().status_code, 204)
        self.assertEqual(self.mine(), [])
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) AS n FROM records WHERE processing_id=%s",
                    (attempt.task.id,),
                ).fetchone(),
                {"n": 1},
            )

    def test_claim_and_revoke_have_one_order(self) -> None:
        self.approve(self.directory()[0]).raise_for_status()
        grant = self.mine()[0]
        run = LiveRun.start(self.online[ID], lambda: True)
        save(self.db, 1, raw(), BytesIO(SAMPLE), on_create=schedule([run]))
        gate = Barrier(2, timeout=5)

        def claim():
            gate.wait()
            return run.claim(self.db)

        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(claim)
            gate.wait()
            self.assertEqual(self.revoke(grant).status_code, 204)
            attempt = job.result(timeout=5)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT status,attempts FROM processing_tasks"
            ).fetchone()
        if attempt is None:
            self.assertEqual(row, {"status": "cancelled", "attempts": 0})
        else:
            self.assertEqual(row, {"status": "running", "attempts": 1})
            self.assertTrue(
                complete(self.db, run, attempt, [], verified=True, current=lambda: True)
            )
        self.assertIsNone(run.claim(self.db))

    def test_disconnect_and_revoke_do_not_leave_active_tasks(self) -> None:
        self.approve(self.directory()[0]).raise_for_status()
        grant = self.mine()[0]
        run = LiveRun.start(self.online[ID], lambda: True)
        for _ in range(12):
            save(self.db, 1, raw(), BytesIO(SAMPLE), on_create=schedule([run]))
        self.assertIsNotNone(run.claim(self.db))
        start = Barrier(2, timeout=5)

        def lose_service() -> int:
            start.wait()
            return run.retire(self.db)

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(lose_service)
            start.wait()
            self.assertEqual(self.revoke(grant).status_code, 204)
            self.assertIn(pending.result(timeout=5), (1, 12))
        self.assertEqual(self.mine(), [])
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) AS n FROM processing_tasks WHERE status IN ('cancelled','failed') AND claim_id IS NULL AND lease_until IS NULL"
                ).fetchone(),
                {"n": 12},
            )
