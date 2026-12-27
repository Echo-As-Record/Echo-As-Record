"""dev0-2 的本人历史、手动重处理和失败重试；只装配隔离测试路由。"""

import asyncio
import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import UUID, uuid4, uuid7

from fastapi.testclient import TestClient
from httpx2 import Response

from src.eupho_core.auth import build_auth_router
from src.eupho_core.config import AuthConfig
from src.eupho_core.http.errors import EuphoAPI, register_error_handlers
from src.eupho_core.processing.capabilities import DescribedProcessor
from src.eupho_core.processing.consents import consent_router
from src.eupho_core.processing.live_api import task_router
from src.eupho_core.processing.live_tasks import LiveRun, schedule
from src.eupho_core.processing.outcomes import Rejection, reject
from src.eupho_core.raw_data.storage import save
from src.tenon_rpc import Frame
from tests import support
from tests.test_auth import ACCOUNT, CREDENTIALS, bearer
from tests.test_live_tasks import OTHER, process, raw
from tests.test_processor_consents import ID, MINE, MODULES, PREFIX, item
from tests.test_raw_api import SAMPLE

PROCESSING = f"{PREFIX}/processing"


def request(revision: str, retry: str | None = None) -> Frame:
    return {
        "request_id": str(uuid7()),
        "policy_revision": revision,
        "retry_processing_id": retry,
    }


class LiveRequestTest(support.DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.online: dict[str, tuple[DescribedProcessor, LiveRun]] = {}
        self.original = self.bind(item("first", "imu"))
        app = EuphoAPI()
        register_error_handlers(app)
        app.state.database = self.db
        app.include_router(
            build_auth_router(AuthConfig(registration_enabled=True)), prefix=PREFIX
        )
        app.include_router(
            consent_router(lambda: {k: v[0] for k, v in self.online.items()}),
            prefix=PREFIX,
        )
        app.include_router(task_router(self.lookup), prefix=PREFIX)
        self.client = self.enterContext(TestClient(app))
        self.headers = self.register("alice")
        self.revision = self.approve()
        self.raw_id = self.upload()
        self.url = f"{PROCESSING}?raw_data_id={self.raw_id}&processor={ID}&limit=1"

    def lookup(self, name: str) -> tuple[DescribedProcessor, LiveRun] | None:
        asyncio.get_running_loop()  # 不能在线程池中读目录
        return self.online.get(name)

    def bind(
        self, candidate: DescribedProcessor, check: Callable[[], bool] = lambda: True
    ) -> LiveRun:
        name = candidate.binding.provider

        def current() -> bool:
            with self.assertRaises(RuntimeError):
                asyncio.get_running_loop()  # 不能从事件循环同步等待自己
            return self.online.get(name) == (candidate, run) and check()

        run = LiveRun.start(candidate, current)
        self.online[name] = candidate, run
        return run

    def register(self, username: str) -> dict[str, str]:
        self.client.post(
            PREFIX + "/auth/register", json=ACCOUNT | {"username": username}
        ).raise_for_status()
        login = self.client.post(
            PREFIX + "/auth/login", json=CREDENTIALS | {"username": username}
        ).raise_for_status()
        return bearer(login.json()["access_token"])

    def upload(self, user: int = 1, **changes: object) -> UUID:
        data = raw(**changes)
        save(self.db, user, data, BytesIO(SAMPLE), on_create=schedule([]))
        return data.id

    def online_revision(self, name: str = ID) -> str:
        entries = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        return next(
            entry["policy_revision"] for entry in entries if entry["id"] == name
        )

    def approve(self, name: str = ID) -> str:
        return (
            self.client.put(
                f"{MINE}/{name}",
                headers=self.headers,
                json={
                    "confirm_inputs": True,
                    "base_policy_revision": self.online_revision(name),
                },
            )
            .raise_for_status()
            .json()["policy_revision"]
        )

    def post(self, body: Frame) -> Response:
        return self.client.post(
            PROCESSING,
            headers=self.headers,
            json={"raw_data_id": str(self.raw_id), "processor": ID} | body,
        )

    def counts(self) -> tuple[int, int]:
        with self.db.connect() as conn:
            (row,) = (
                conn.execute("""SELECT (SELECT count(*) FROM processing_tasks) AS tasks,
                (SELECT count(*) FROM processing_requests) AS receipts""").fetchall()
            )
        return row["tasks"], row["receipts"]

    def test_account_scoped_history_and_requests(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).json(),
            {"items": [], "next_cursor": None},
        )
        body = request(self.revision)
        task = self.post(body).raise_for_status().json()
        detail = f"{PREFIX}/processing/{task['id']}"
        self.headers = self.register("beta")
        revision = self.approve()
        for url in (self.url, detail):
            self.assertEqual(
                self.client.get(url, headers=self.headers).status_code, 404
            )
        self.assertEqual(self.post(request(revision)).status_code, 404)
        self.upload(user=2, id=self.raw_id)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).json(),
            {"items": [], "next_cursor": None},
        )
        self.assertEqual(self.post(body).status_code, 409)
        self.assertEqual(self.post(request(revision, task["id"])).status_code, 409)
        second = (
            self.post(body | {"policy_revision": revision}).raise_for_status().json()
        )
        self.assertNotEqual(second["id"], task["id"])
        self.assertEqual(self.counts(), (2, 2))

    def test_only_collection_accepts_new_request_shape(self) -> None:
        old = f"{PREFIX}/raw-data/{self.raw_id}/processing/{ID}"
        body = request(self.revision)
        self.assertEqual(self.client.get(old, headers=self.headers).status_code, 404)
        self.assertEqual(
            self.client.post(old, headers=self.headers, json=body).status_code, 404
        )
        for partial in (
            body,
            body | {"processor": ID},
            body | {"raw_data_id": str(self.raw_id)},
        ):
            self.assertEqual(
                self.client.post(
                    PROCESSING, headers=self.headers, json=partial
                ).status_code,
                422,
            )
        self.assertEqual(self.counts(), (0, 0))

    def test_requires_online_revision_matching_scope_and_declaration(self) -> None:
        body = request(self.revision)
        for fields in (
            {"raw_data_id": str(uuid4())},
            {"processor": "lab.example"},
            {"processor_id": ID},
            {"request_id": str(uuid4())},
            {"policy_revision": str(uuid7())},
            {"policy_revision": "A" * 64},
            {"retry_processing_id": str(uuid4())},
            {"run_id": str(uuid7())},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.post(body | fields).status_code, 422)
        self.bind(item("expanded", "imu", "audio"))
        self.assertEqual(self.post(body).status_code, 409)
        current = self.online_revision()
        for kind, status in (("audio", 403), ("gps", 422)):
            target = {"raw_data_id": str(self.upload(type=kind))}
            self.assertEqual(self.post(request(current) | target).status_code, status)
        (mine,) = (
            self.client.get(MINE, headers=self.headers)
            .raise_for_status()
            .json()["grants"]
        )
        self.assertEqual(self.post(request(mine["policy_revision"])).status_code, 409)
        self.client.delete(
            f"{MINE}/{ID}",
            headers=self.headers,
            params={"base_policy_revision": mine["policy_revision"]},
        ).raise_for_status()
        self.assertEqual(self.post(request(current)).status_code, 403)
        self.approve()
        self.assertEqual(self.post(request(current)).status_code, 409)
        self.assertEqual(self.counts(), (0, 0))

    def test_rejection_replays_as_history_not_as_work_and_survives_offline(
        self,
    ) -> None:
        body = request(self.revision)
        task = self.post(body).raise_for_status().json()
        attempt = self.original.claim(self.db)
        assert attempt is not None
        self.assertEqual(self.post(body).json()["status"], "running")
        refusal = Rejection(reason="unsupported", message="暂不支持这种格式")
        self.assertTrue(
            reject(self.db, self.original, attempt, refusal, current=lambda: True)
        )
        rejected = self.post(body).raise_for_status().json()
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejection"], refusal.model_dump())
        self.assertFalse(
            {"run_id", "claim_id", "policy_revision", "user_id"} & rejected.keys()
        )
        self.assertEqual(self.post(request(self.revision, task["id"])).status_code, 409)
        self.online.clear()
        self.assertEqual(self.post(body).status_code, 503)
        detail = f"{PREFIX}/processing/{task['id']}"
        self.assertEqual(self.client.get(detail, headers=self.headers).json(), rejected)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).json(),
            {"items": [rejected], "next_cursor": None},
        )
        self.assertEqual(self.counts(), (1, 1))
        self.bind(item("next", "imu"))
        fresh = self.post(request(self.online_revision())).raise_for_status().json()
        self.assertNotEqual(fresh["id"], task["id"])
        page = self.client.get(self.url, headers=self.headers).raise_for_status().json()
        self.assertEqual(page["items"], [fresh])
        self.assertIsNotNone(page["next_cursor"])
        self.assertEqual(self.client.get(detail, headers=self.headers).json(), rejected)

    def test_explicit_retry_moves_failure_to_new_run_only_once(self) -> None:
        body = request(self.revision)
        first = self.post(body).raise_for_status().json()
        self.assertIsNotNone(self.original.claim(self.db))
        self.assertEqual(self.original.retire(self.db), 1)
        self.assertEqual(self.post(body).status_code, 503)
        replacement = self.bind(item("replacement", "imu"))
        revision = self.online_revision()
        self.assertEqual(self.post(body).status_code, 409)
        self.assertEqual(
            self.post(body | {"policy_revision": revision}).status_code, 409
        )
        retry = request(revision, first["id"])
        queued = self.post(retry).raise_for_status().json()
        self.assertEqual(queued["id"], first["id"])
        self.assertEqual(queued["attempts"], 1)
        self.assertIsNone(queued["failure"])
        self.assertEqual(self.post(retry).json(), queued)
        self.assertEqual(
            self.post(retry | {"retry_processing_id": None}).status_code, 409
        )
        attempt = replacement.claim(self.db)
        assert attempt is not None
        self.assertEqual(attempt.task.attempts, 2)
        self.assertEqual(attempt.run_id, replacement.id)
        self.assertEqual(replacement.retire(self.db), 1)
        self.assertEqual(self.counts(), (1, 2))

    def test_legacy_receipt_and_mismatched_failures_cannot_be_retried(self) -> None:
        old = request(self.revision)
        with self.db.connect() as conn:
            (policy,) = conn.execute(
                "SELECT policy_revision FROM processor_access"
            ).fetchall()
            saved = policy["policy_revision"]
            version = self.original.processor.version
            legacy, changed, stale = uuid7(), uuid7(), uuid7()
            for task_id, run_id, software, revision in (
                (legacy, None, version, saved),
                (changed, self.original.id, "0.1.0", saved),
                (stale, self.original.id, version, uuid7()),
            ):
                conn.execute(
                    """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
                       policy_revision,run_id,status,attempts,failure) VALUES(1,%s,%s,%s,%s,%s,%s,'failed',1,'interrupted')""",
                    (task_id, self.raw_id, ID, software, revision, run_id),
                )
            conn.execute(
                """INSERT INTO processing_requests(user_id,request_id,processing_id,retry,policy_revision)
                   VALUES (1,%s,%s,false,%s)""",
                (old["request_id"], legacy, saved),
            )
        self.assertEqual(
            self.client.get(
                f"{PREFIX}/processing/{legacy}", headers=self.headers
            ).json()["status"],
            "failed",
        )
        self.assertEqual(self.post(old).status_code, 409)
        for task_id in (legacy, changed, stale):
            self.assertEqual(
                self.post(request(self.revision, str(task_id))).status_code, 409
            )
        self.assertEqual(self.counts(), (3, 1))

    def test_concurrent_duplicate_and_active_batch_exclusion(self) -> None:
        body = request(self.revision)
        gate = Barrier(2, timeout=5)

        def submit(_: int) -> Frame:
            gate.wait()
            return self.post(body).raise_for_status().json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(submit, range(2))
        self.assertEqual(first, second)
        self.assertEqual(self.post(request(self.revision)).status_code, 409)
        self.assertEqual(
            self.post(body | {"raw_data_id": str(self.upload())}).status_code, 409
        )
        self.assertEqual(self.counts(), (1, 1))

    def test_one_request_id_cannot_enqueue_two_processors(self) -> None:
        self.bind(process(OTHER))
        revisions = {ID: self.revision, OTHER: self.approve(OTHER)}
        gate = Barrier(2, timeout=5)
        body = request(self.revision)

        def submit(name: str) -> int:
            gate.wait()
            return self.post(
                body | {"processor": name, "policy_revision": revisions[name]}
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, revisions)), [200, 409])
        self.assertEqual(self.counts(), (1, 1))

    def test_binding_lost_while_waiting_for_policy_lock(self) -> None:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.db.connect() as conn:
                conn.execute("SELECT * FROM processor_access FOR UPDATE")
                pending = pool.submit(self.post, request(self.revision))
                end = monotonic() + 4
                while not conn.execute(
                    """SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                       AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"""
                ).fetchone():
                    self.assertLess(monotonic(), end)
                    conn.execute("SELECT pg_stat_clear_snapshot()")
                    sleep(0.01)
                self.bind(item("replacement", "imu"))
            self.assertEqual(pending.result().status_code, 503)
        self.assertEqual(self.counts(), (0, 0))

    def test_binding_lost_before_commit_rolls_back_task_and_receipt(self) -> None:
        # enter 加锁前后、策略锁后均有效，最后一次核对才失效。
        self.bind(item("first", "imu"), Mock(side_effect=[True, True, True, False]))
        revision = self.online_revision(ID)
        self.assertNotEqual(revision, self.revision)
        self.assertEqual(self.post(request(revision)).status_code, 503)
        self.assertEqual(self.counts(), (0, 0))

    def test_reject_ambiguous_submission_before_any_work(self) -> None:
        body = json.dumps(
            {"raw_data_id": str(self.raw_id), "processor": ID} | request(self.revision)
        )
        for key in ("processor", "raw_data_id", "request_id", "retry_processing_id"):
            with self.subTest(key=key):
                wire = '{"' + key + '":null,' + body[1:]
                reply = self.client.post(
                    PROCESSING,
                    content=wire,
                    headers=self.headers | {"Content-Type": "application/json"},
                )
                self.assertEqual(reply.status_code, 400)
                self.assertTrue(reply.json()["type"].endswith("/invalid-json"))
        self.assertEqual(self.counts(), (0, 0))
