"""真实收件 → 账号策略 → 持久任务 → 原子记录；所有对话与账号均为合成。"""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7

from httpx2 import Response

from auth import create_admin
from conversation_processor import extract
from processing import CONVERSATION, PROCESSORS, Task
from processing_worker import claim_next, finish, run_once
from record_storage import register_format
from test_auth import CREDENTIALS, LOGIN, PASSWORD, bearer
from test_raw_api import ROOT, UploadCase, capture

POLICY = f"/api/dev0-1/processors/{CONVERSATION.id}/access"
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
            "type": CONVERSATION.raw_type,
            "format": CONVERSATION.raw_format,
            "file_name": "test.json",
            "media_type": "application/json",
            "started_at": START,
            "ended_at": END,
            "timezone": "UTC",
        }
        self.url = f"{ROOT}/{self.source['id']}/processing/{CONVERSATION.id}"

    def configure(self, enabled: bool, revision: str | None = None) -> str:
        return (
            self.client.put(
                POLICY,
                headers=self.headers,
                json={"enabled": enabled, "policy_revision": revision},
            )
            .raise_for_status()
            .json()["policy_revision"]
        )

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
        self.assertEqual(
            self.client.get(POLICY, headers=self.headers).json(),
            {"enabled": False, "policy_revision": None},
        )
        self.assertEqual(self.client.get(POLICY).status_code, 401)
        self.assertEqual(self.put(self.source, self.payload).status_code, 201)
        self.assertEqual(self.submit(str(uuid7()), str(uuid7())).status_code, 403)
        revision = self.configure(True)
        self.assertEqual(self.configure(True, revision), revision)
        self.assertEqual(self.put(self.source, self.payload).status_code, 200)
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).json(), {"latest": None}
        )
        self.put(self.data).raise_for_status()
        self.assertFalse(run_once(self.db))
        key = str(uuid7())
        first = self.submit(revision, key).raise_for_status().json()
        self.assertEqual(self.submit(revision, key).json(), first)
        self.assertEqual(self.submit(revision, str(uuid7())).status_code, 409)
        self.assertTrue(run_once(self.db))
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
        self.assertTrue(run_once(self.db))
        results = self.client.get(
            RECORDS, headers=self.headers, params={"type": "conversation_message"}
        ).json()["items"]
        self.assertEqual(len(results), 4)
        self.assertIn(edited, results)
        self.assertFalse(run_once(self.db))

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
        self.assertFalse(run_once(self.db))

    def test_upload_failure_leaves_no_queued_or_partial_state(self) -> None:
        self.configure(True)
        with (
            patch("raw_storage.sync_directory", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.put(self.source, self.payload)
        self.assertFalse(run_once(self.db))
        self.assertEqual(
            self.client.get(self.url, headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.client.get(RECORDS, headers=self.headers).json()["items"], []
        )
        self.put(self.source, self.payload).raise_for_status()
        self.assertTrue(run_once(self.db))
        self.assertEqual(self.latest().result_count, 2)

    def test_mismatch_invalid_policy_and_hidden_claim(self) -> None:
        self.assertEqual(
            self.client.put(
                POLICY,
                headers=self.headers,
                json={"enabled": 1, "policy_revision": None},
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
        claim = claim_next(self.db)
        assert claim is not None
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
            return run_once(self.db)

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(worker, range(2))), [False, True])
        self.assertEqual(self.latest().id, task.id)
        self.assertEqual(self.latest().result_count, 2)
        self.assertEqual(self.put(self.source, self.payload).status_code, 200)
        self.assertFalse(run_once(self.db))

    def test_policy_revocation_prevents_late_commit_even_after_reenable(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        claim = claim_next(self.db)
        assert claim is not None
        disabled = self.configure(False, revision)
        self.assertEqual(
            self.client.put(
                POLICY,
                headers=self.headers,
                json={"enabled": True, "policy_revision": revision},
            ).status_code,
            409,
        )
        self.configure(True, disabled)
        self.assertFalse(finish(self.db, claim, extract(self.payload)))
        self.assertEqual(self.latest().status, "cancelled")
        self.assertEqual(self.submit(revision, str(uuid7())).status_code, 409)
        self.assertFalse(run_once(self.db))
        self.assertEqual(
            len(self.client.get(RECORDS, headers=self.headers).json()["items"]), 1
        )

    def test_expired_attempt_and_explicit_retry_do_not_replay(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()
        old = claim_next(self.db)
        assert old is not None
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET lease_until=now()-interval '1 second'"
            )
        self.assertFalse(run_once(self.db))
        self.assertEqual(self.latest().failure, "interrupted")
        key = str(uuid7())
        task_id = str(old.task.id)
        self.submit(revision, key, task_id).raise_for_status()
        claim = claim_next(self.db)
        assert claim is not None
        self.assertFalse(finish(self.db, old, extract(self.payload)))
        self.assertTrue(finish(self.db, claim, extract(self.payload)))
        self.assertFalse(finish(self.db, claim, extract(self.payload)))
        self.assertEqual(
            self.submit(revision, key, task_id).json()["status"], "succeeded"
        )
        self.assertEqual(self.latest().attempts, 2)
        self.assertEqual(self.latest().id, old.task.id)
        self.assertFalse(run_once(self.db))

    def test_failure_and_successful_empty_are_distinct(self) -> None:
        self.configure(True)
        for content, expected in (
            (b"not JSON", ("failed", None, "invalid-input")),
            (conversation("tool"), ("succeeded", 0, None)),
        ):
            source = self.source | {
                k: v
                for k, v in capture(content).items()
                if k in ("id", "file_size_bytes", "sha256")
            }
            self.put(source, content).raise_for_status()
            self.assertTrue(run_once(self.db))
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
        self.assertFalse(self.client.get(POLICY, headers=other).json()["enabled"])
        self.put(self.source, self.payload, headers=other).raise_for_status()
        self.assertIsNone(self.client.get(self.url, headers=other).json()["latest"])
        self.assertTrue(run_once(self.db))
        self.assertFalse(run_once(self.db))
        self.assertEqual(
            len(self.client.get(RECORDS, headers=other).json()["items"]), 1
        )
        self.assertEqual(
            self.submit(revision, str(uuid7()), str(uuid7())).status_code, 409
        )

    def test_invalid_result_rolls_back_every_item(self) -> None:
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

        def invalid(payload: bytes) -> list[dict[str, object]]:
            first, last = extract(payload)
            del last["content"]
            return [first, last | {"format": "demo.test.v1", "data": {"n": False}}]

        with patch.dict(
            PROCESSORS, {CONVERSATION.id: replace(CONVERSATION, run=invalid)}
        ):
            self.assertTrue(run_once(self.db))
        self.assertEqual(self.latest().failure, "invalid-result")
        self.assertEqual(
            len(self.client.get(RECORDS, headers=self.headers).json()["items"]), 1
        )

    def test_forged_result_identity_and_unavailable_original(self) -> None:
        revision = self.configure(True)
        self.put(self.source, self.payload).raise_for_status()

        def forged(payload: bytes) -> list[dict[str, object]]:
            return [extract(payload)[0] | {"user_id": 2, "raw_data_id": str(uuid7())}]

        with patch.dict(
            PROCESSORS, {CONVERSATION.id: replace(CONVERSATION, run=forged)}
        ):
            self.assertTrue(run_once(self.db))
        self.assertEqual(self.latest().failure, "invalid-result")
        self.submit(revision, str(uuid7()), str(self.latest().id)).raise_for_status()
        (self.db.directory / f"1-{self.source['id']}").write_bytes(b"broken")
        self.assertTrue(run_once(self.db))
        self.assertEqual(self.latest().failure, "source-unavailable")
