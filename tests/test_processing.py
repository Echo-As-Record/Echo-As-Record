"""真实收件 → 账号策略 → 持久任务 → 原子记录；所有对话与账号均为合成。"""

import asyncio
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid7

from httpx2 import Response
from psycopg.types.json import Json

from modules.conversation.conversation_processor import extract
from modules.conversation.tenon_conversation import read_window
from src.ear_core.auth import create_admin
from src.ear_core.modules.installation import upgrade_builtin
from src.ear_core.processing.context import TaskLane
from src.ear_core.processing.registry import TASK_SERVICE, executable_registrations
from src.ear_core.processing.tasks import CONVERSATION, SPEECH, Task
from src.ear_core.processing.worker import Claim, claim_next, finish, recover_expired
from src.ear_core.records.storage import register_format
from src.ear_core.tenon import Core
from src.tenon_rpc import Frame, Link
from tests.test_auth import CREDENTIALS, LOGIN, PASSWORD, bearer
from tests.test_processor_delivery import proof
from tests.test_raw_api import ROOT, UploadCase, capture
from tools.tenon_packages import build

MODULES = "/api/dev0-1/modules"
LEGACY = f"/api/dev0-1/processors/{CONVERSATION.id}/access"
TASKS = "/api/dev0-1/processing"
RECORDS = "/api/dev0-1/records"
START = "2026-12-21T01:00:00Z"
END = "2026-12-21T01:00:10Z"


def conversation(*roles: str) -> bytes:
    return json.dumps(
        {
            "session_id": "synthetic",
            "agent": "demo",
            "started_at": START,
            "ended_at": END,
            "timezone": "UTC",
            "messages": [
                {"id": str(i), "role": role, "timestamp": START, "content": "合成样例"}
                for i, role in enumerate(roles)
            ],
        }
    ).encode()


class ConversationTest(TestCase):
    def test_reject_invalid_fragments(self) -> None:
        valid = conversation("user", "assistant")
        for invalid in (
            b"\xff",
            b"[]",
            b"x" * 1048577,
            conversation("unknown"),
            valid.replace(b'"id": "1"', b'"id": "0"'),
            valid.replace(b'"agent":', b'"agent": "a", "agent":'),
            valid.replace(
                b'"timestamp": "' + START.encode(), b'"timestamp": "' + END.encode()
            ),
            valid.replace(b'"messages": [', b'"messages": [false,'),
        ):
            with self.assertRaises(ValueError):
                extract(invalid)
        self.assertEqual(extract(conversation("tool")), [])


class ProcessingTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.payload = conversation("user", "tool", "assistant")
        self.source = capture(self.payload) | {
            "type": CONVERSATION.spec.inputs[0].type,
            "format": "demo.conversation.v1",
            "file_name": "test.json",
            "media_type": "application/json",
            "started_at": START,
            "ended_at": END,
            "timezone": "UTC",
        }
        self.url = f"{ROOT}/{self.source['id']}/processing/{CONVERSATION.id}"

        self.entry = self.module(CONVERSATION.id)
        self.path_to_module = f"{MODULES}/{self.entry['installation_id']}"

    def module(self, module_id: str) -> Frame:
        entries = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        return next(entry for entry in entries if entry["id"] == module_id)

    def change(self, enabled: bool, revision: str) -> Response:
        return self.client.put(
            self.path_to_module + "/access",
            headers=self.headers,
            json={
                "enabled": enabled,
                "base_policy_revision": revision,
                "granted_permissions": [],
            },
        )

    def configure(self, enabled: bool, revision: str | None = None) -> str:
        return (
            self.change(enabled, revision or self.entry["policy_revision"])
            .raise_for_status()
            .json()["policy_revision"]
        )

    def claim(self) -> Claim:
        claimed = claim_next(self.db, CONVERSATION.id)
        assert claimed is not None
        return claimed

    def migrate(self) -> None:
        build(self.base / "packages")
        self.package = self.base / "packages" / "conversation"
        upgrade_builtin(self.db, self.package, UUID(self.entry["app_revision"]))
        self.entry = self.module(CONVERSATION.id)

    async def dispatch(self, claim: Claim, rows: list[dict[str, object]]) -> None:
        # 只替换 Tenon 路由，实际验收交付、读取、提交和事务边界。
        (entry,) = executable_registrations(self.db)
        p = entry.processor
        link = Link(asyncio.StreamReader())
        link.refresh(
            {
                "service": p.service,
                "revision": 1,
                "bindings": [
                    {"provider": p.id, "version": p.spec.version, "id": "fixture"}
                ],
            }
        )
        core = Core(link)
        core.db = self.db
        lane = core.lanes[p.id] = TaskLane(self.db, link, p)

        async def call(method: str, args: Frame) -> Frame:
            return await core.read(
                1,
                {
                    "service": TASK_SERVICE,
                    "version": "1.0",
                    "method": method,
                    "arguments": args,
                    "caller": {"module": p.id, "instance": "fixture"},
                },
            )

        async def process(ctx: Frame) -> None:
            auth = {"handle": ctx["handle"]}
            chunk = await call("next", auth | {"offset": 0})
            data = await read_window(chunk, ctx["file_size_bytes"])
            try:
                extract(data)
            except ValueError:
                await call("fail", auth | {"reason": "invalid-input"})
                return
            await call(
                "complete",
                auth
                | {
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "records": rows,
                },
            )

        async with asyncio.TaskGroup() as group:

            async def start(
                binding: str, method: str, args: Frame, *, target: tuple[str, str, str]
            ) -> Frame:
                self.assertEqual(
                    (binding, method, target),
                    ("fixture", "start", (p.service, p.id, p.spec.version)),
                )
                self.assertEqual(set(args), {"ticket"})
                ctx = await call("accept", args | {"proof": proof(self.package)})
                group.create_task(process(ctx))
                return {"accepted": True}

            with patch.object(link, "call", side_effect=start):
                async with asyncio.timeout(10):
                    await lane.dispatch(claim, "fixture")

    def latest(self) -> Task:
        return Task.model_validate(
            self.client.get(self.url, headers=self.headers)
            .raise_for_status()
            .json()["latest"]
        )

    def submit(self, revision: str, key: str, retry: str | None = None) -> Response:
        return self.client.post(
            self.url,
            headers=self.headers,
            json={
                "request_id": key,
                "policy_revision": revision,
                "retry_processing_id": retry,
            },
        )

    def test_opt_in_matching_and_manual_reprocessing(self) -> None:
        self.assertFalse(self.entry["enabled"])
        self.assertEqual(self.client.get(MODULES).status_code, 401)
        self.assertEqual(self.put(self.source, self.payload).status_code, 201)
        self.assertEqual(self.submit(str(uuid7()), str(uuid7())).status_code, 403)
        revision = self.configure(True)
        self.assertEqual(self.configure(True, revision), revision)
        self.assertEqual(self.put(self.source, self.payload).status_code, 200)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).json(), {"latest": None}
        )
        self.put(self.data).raise_for_status()
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        key = str(uuid7())
        first = self.submit(revision, key).raise_for_status().json()
        self.assertEqual(self.submit(revision, key).json(), first)
        self.assertEqual(self.submit(revision, str(uuid7())).status_code, 409)
        self.assertTrue(finish(self.db, self.claim(), extract(self.payload)))
        done = self.latest()
        self.assertEqual(
            (done.status, done.result_count, done.attempts), ("succeeded", 2, 1)
        )
        self.assertEqual(
            self.submit(revision, key).json(), done.model_dump(mode="json")
        )
        self.assertEqual(self.submit(revision, key, str(done.id)).status_code, 409)
        rows = self.client.get(
            RECORDS, params={"processing_id": str(done.id)}, headers=self.headers
        ).json()["items"]
        self.assertEqual(
            {row["content"] for row in rows},
            {"用户发言：合成样例", "助手发言：合成样例"},
        )
        for row in rows:
            self.assertEqual(
                (row["producer"], row["raw_data_id"], row["user_id"]),
                (CONVERSATION.id, self.source["id"], 1),
            )
        edited = (
            self.client.patch(
                f"{RECORDS}/{rows[0]['id']}",
                params={"base_revision": rows[0]["revision"]},
                headers=self.headers,
                json={"content": "保留手改"},
            )
            .raise_for_status()
            .json()
        )
        second = self.submit(revision, str(uuid7())).raise_for_status().json()
        self.assertNotEqual(first["id"], second["id"])
        self.assertTrue(finish(self.db, self.claim(), extract(self.payload)))
        results = self.client.get(
            RECORDS, headers=self.headers, params={"type": "conversation_message"}
        ).json()["items"]
        self.assertEqual(len(results), 4)
        self.assertIn(edited, results)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))

    def install_processor(self, name: str, version: str = "0.1.0") -> UUID:
        installation = uuid7()
        definition = {"id": name, "role": "processor", "name": name, "version": version}
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
                VALUES(%s,%s,%s,%s,'{}')""",
                (name, installation, uuid7(), Json(definition)),
            )
        return installation

    def test_retired_installations_are_hidden_not_erased(self) -> None:
        for processor in ("demo.audio.main", "demo.segments.main"):
            installation = self.install_processor(processor)
            revision = uuid7()
            with self.db.connect() as conn:
                conn.execute(
                    "INSERT INTO processor_access(user_id,processor,enabled,policy_revision) VALUES(1,%s,true,%s)",
                    (processor, revision),
                )
            path = f"{MODULES}/{installation}"
            self.assertEqual(
                self.client.get(path, headers=self.headers).status_code, 404
            )
            self.assertEqual(
                self.client.put(
                    path + "/access",
                    headers=self.headers,
                    json={
                        "enabled": True,
                        "base_policy_revision": str(revision),
                        "granted_permissions": [],
                    },
                ).status_code,
                404,
            )
            legacy = f"/api/dev0-1/processors/{processor}/access"
            self.assertEqual(
                self.client.get(legacy, headers=self.headers).status_code, 404
            )
            self.assertEqual(
                self.client.put(
                    legacy,
                    headers=self.headers,
                    json={"enabled": True, "policy_revision": str(revision)},
                ).status_code,
                404,
            )
            with self.db.connect() as conn:
                self.assertEqual(
                    conn.execute(
                        """SELECT enabled,policy_revision FROM processor_access p JOIN module_installations m ON m.id=p.processor
                        WHERE m.installation_id=%s AND p.user_id=1""",
                        (installation,),
                    ).fetchone(),
                    {"enabled": True, "policy_revision": revision},
                )
        self.assertEqual(
            self.client.get(MODULES, headers=self.headers).json()["modules"],
            [self.entry],
        )
        # 即使升级前的开关为开，新收件也不再创建旧任务。历史批次按 ID 仍可读。
        self.put(
            self.data | {"type": "audio", "media_type": "audio/wav"}
        ).raise_for_status()
        batch = uuid7()
        with self.db.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM processing_tasks").fetchone())
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
                    policy_revision,status,attempts,result_count)
                SELECT user_id,%s,%s,processor,'0.1.0',policy_revision,'succeeded',1,1
                FROM processor_access WHERE user_id=1 AND processor='demo.audio.main'""",
                (batch, uuid7()),
            )
        history = (
            self.client.get(f"{TASKS}/{batch}", headers=self.headers)
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            (history["processor"], history["status"]), ("demo.audio.main", "succeeded")
        )

    def test_manual_revision_is_scoped_and_legacy_replay_uses_same_receipt(
        self,
    ) -> None:
        self.assertEqual(self.client.get(LEGACY).status_code, 401)
        self.assertEqual(
            self.client.get(LEGACY, headers=self.headers).json(),
            {"enabled": False, "policy_revision": None},
        )
        self.put(self.source, self.payload).raise_for_status()
        revision = self.configure(True)
        self.assertEqual(revision, self.module(CONVERSATION.id)["policy_revision"])
        legacy = self.client.get(LEGACY, headers=self.headers).raise_for_status().json()
        self.assertTrue(legacy["enabled"])
        old = legacy["policy_revision"]
        self.assertEqual(UUID(old).version, 7)
        key = str(uuid7())
        self.assertEqual(self.submit("invalid", key).status_code, 422)
        self.install_processor(SPEECH.id, SPEECH.version)
        foreign = self.module(SPEECH.id)["policy_revision"]
        for stale in (foreign, self.entry["policy_revision"], str(uuid7())):
            self.assertEqual(self.submit(stale, key).status_code, 409)
        queued = self.submit(old, key).raise_for_status().json()
        self.assertEqual(self.submit(revision, key).raise_for_status().json(), queued)
        self.client.put(
            LEGACY, headers=self.headers, json=legacy | {"enabled": False}
        ).raise_for_status()
        self.assertEqual(self.latest().status, "cancelled")
        self.assertEqual(self.change(True, revision).status_code, 409)
        self.assertEqual(
            self.client.put(LEGACY, headers=self.headers, json=legacy).status_code, 409
        )
        current = self.configure(True, self.module(CONVERSATION.id)["policy_revision"])
        for stale in (revision, old):
            self.assertEqual(self.submit(stale, key).status_code, 409)
        self.assertEqual(self.submit(current, key).status_code, 409)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))

    def test_concurrent_manual_submission_and_queued_disable(self) -> None:
        self.put(self.source, self.payload).raise_for_status()
        revision = self.configure(True)
        key = str(uuid7())
        ready = Barrier(2, timeout=10)

        def submit(_: int) -> Response:
            ready.wait()
            return self.submit(revision, key)

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(submit, range(2))
        self.assertEqual(
            first.raise_for_status().json(), second.raise_for_status().json()
        )
        self.assertEqual(self.latest().attempts, 0)
        self.configure(False, revision)
        self.assertEqual(self.latest().status, "cancelled")
        self.assertEqual(self.submit(revision, key).status_code, 403)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))

    def test_upload_failure_leaves_no_queued_or_partial_state(self) -> None:
        self.configure(True)
        with (
            patch("src.ear_core.raw_data.storage.sync_directory", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.put(self.source, self.payload)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.client.get(RECORDS, headers=self.headers).json()["items"], []
        )
        self.put(self.source, self.payload).raise_for_status()
        self.assertTrue(finish(self.db, self.claim(), extract(self.payload)))
        self.assertEqual(self.latest().result_count, 2)

    def test_mismatch_invalid_policy_and_hidden_claim(self) -> None:
        self.assertEqual(
            self.client.put(
                self.path_to_module + "/access",
                headers=self.headers,
                json={
                    "enabled": 1,
                    "base_policy_revision": self.entry["policy_revision"],
                    "granted_permissions": [],
                },
            ).status_code,
            422,
        )
        revision = self.configure(True)
        self.put(self.data).raise_for_status()
        wrong = f"{ROOT}/{self.data['id']}/processing/{CONVERSATION.id}"
        self.assertEqual(
            self.client.post(
                wrong,
                headers=self.headers,
                json={
                    "request_id": str(uuid7()),
                    "policy_revision": revision,
                    "retry_processing_id": None,
                },
            ).status_code,
            422,
        )
        self.put(self.source, self.payload).raise_for_status()
        claim = self.claim()
        public = (
            self.client.get(f"{TASKS}/{claim.task.id}", headers=self.headers)
            .raise_for_status()
            .json()
        )
        self.assertEqual(set(public), set(Task.model_fields))
        self.assertNotIn(str(claim.claim_id), str(public))
        self.assertEqual(
            self.client.post(
                f"{TASKS}/{claim.task.id}", headers=self.headers, json={}
            ).status_code,
            405,
        )

    def test_automatic_upload_duplicate_and_competing_workers(self) -> None:
        self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        task = self.latest()
        self.assertEqual(task.status, "queued")
        self.assertEqual(self.put(self.source, self.payload).status_code, 200)
        barrier = Barrier(2, timeout=10)

        def worker(_: int) -> bool:
            barrier.wait()
            claim = claim_next(self.db, CONVERSATION.id)
            return claim is not None and finish(self.db, claim, extract(self.payload))

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(worker, range(2))), [False, True])
        self.assertEqual(self.latest().id, task.id)
        self.assertEqual(self.latest().result_count, 2)
        self.assertEqual(self.put(self.source, self.payload).status_code, 200)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))

    def test_policy_revocation_prevents_late_commit_even_after_reenable(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        claim = self.claim()
        disabled = self.configure(False, revision)
        self.assertEqual(self.change(True, revision).status_code, 409)
        self.configure(True, disabled)
        self.assertFalse(finish(self.db, claim, extract(self.payload)))
        self.assertEqual(self.latest().status, "cancelled")
        self.assertEqual(self.submit(revision, str(uuid7())).status_code, 409)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        self.assertEqual(
            len(self.client.get(RECORDS, headers=self.headers).json()["items"]), 1
        )

    def test_expired_attempt_and_explicit_retry_do_not_replay(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        old = self.claim()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET lease_until=now()-interval '1 second'"
            )
        self.assertEqual(recover_expired(self.db), 1)
        self.assertEqual(recover_expired(self.db), 0)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        self.assertEqual(self.latest().failure, "interrupted")
        key = str(uuid7())
        task_id = str(old.task.id)
        self.submit(revision, key, task_id).raise_for_status()
        claim = self.claim()
        self.assertFalse(finish(self.db, old, extract(self.payload)))
        self.assertTrue(finish(self.db, claim, extract(self.payload)))
        self.assertFalse(finish(self.db, claim, extract(self.payload)))
        self.assertEqual(
            self.submit(revision, key, task_id).json()["status"], "succeeded"
        )
        self.assertEqual(self.latest().attempts, 2)
        self.assertEqual(self.latest().id, old.task.id)
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))

    def test_failure_and_successful_empty_are_distinct(self) -> None:
        self.migrate()
        self.configure(True)
        for content, expected in (
            (b"\xff", ("failed", None, "invalid-input")),
            (conversation("tool"), ("succeeded", 0, None)),
        ):
            source = self.source | {
                k: v
                for k, v in capture(content).items()
                if k in ("id", "file_size_bytes", "sha256")
            }
            self.put(source, content).raise_for_status()
            asyncio.run(self.dispatch(self.claim(), []))
            url = f"{ROOT}/{source['id']}/processing/{CONVERSATION.id}"
            latest = self.client.get(url, headers=self.headers).json()["latest"]
            self.assertEqual(
                (latest["status"], latest["result_count"], latest["failure"]), expected
            )

    def test_account_and_source_isolation(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        task = self.latest()
        create_admin(self.db, "other", PASSWORD)
        other = bearer(
            self.client.post(LOGIN, json=CREDENTIALS | {"username": "other"}).json()[
                "access_token"
            ]
        )
        self.assertEqual(self.client.get(self.url, headers=other).status_code, 404)
        self.assertEqual(
            self.client.get(f"{TASKS}/{task.id}", headers=other).status_code, 404
        )
        other_entry = (
            self.client.get(self.path_to_module, headers=other)
            .raise_for_status()
            .json()
        )
        self.assertFalse(other_entry["enabled"])
        self.assertEqual(
            self.submit(other_entry["policy_revision"], str(uuid7())).status_code, 409
        )
        self.put(self.source, self.payload, headers=other).raise_for_status()
        self.assertIsNone(self.client.get(self.url, headers=other).json()["latest"])
        self.assertTrue(finish(self.db, self.claim(), extract(self.payload)))
        self.assertIsNone(claim_next(self.db, CONVERSATION.id))
        self.assertEqual(
            len(self.client.get(RECORDS, headers=other).json()["items"]), 1
        )
        self.assertEqual(
            self.submit(revision, str(uuid7()), str(uuid7())).status_code, 409
        )

    def test_invalid_result_rolls_back_every_item(self) -> None:
        self.migrate()
        self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        with self.db.connect() as conn:
            register_format(
                conn,
                "demo.test.v1",
                {
                    "type": "object",
                    "properties": {"n": {"type": "integer"}},
                    "required": ["n"],
                },
                "共 {n} 项",
            )

        first, last = extract(self.payload)
        del last["content"]
        rows = [first, last | {"format": "demo.test.v1", "data": {"n": False}}]
        asyncio.run(self.dispatch(self.claim(), rows))
        self.assertEqual(self.latest().failure, "invalid-result")
        self.assertEqual(
            len(self.client.get(RECORDS, headers=self.headers).json()["items"]), 1
        )

    def test_forged_result_identity_and_unavailable_original(self) -> None:
        self.migrate()
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()

        forged = extract(self.payload)[0] | {"user_id": 2, "raw_data_id": str(uuid7())}
        asyncio.run(self.dispatch(self.claim(), [forged]))
        self.assertEqual(self.latest().failure, "invalid-result")
        self.submit(revision, str(uuid7()), str(self.latest().id)).raise_for_status()
        (self.db.directory / f"1-{self.source['id']}").write_bytes(b"broken")
        asyncio.run(self.dispatch(self.claim(), []))
        self.assertEqual(self.latest().failure, "source-unavailable")
