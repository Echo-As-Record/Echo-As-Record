"""合成在线处理器：HTTP 授权、上传和显式重试走真实路径，测试自行控制领取时机。"""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid7

from fastapi.testclient import TestClient
from tenon_sdk import Binding, Pipe

from src.eupho_core.common import API_PREFIX
from src.eupho_core.config import AuthConfig
from src.eupho_core.database import Database
from src.eupho_core.processing.capabilities import DescribedProcessor, parse_description
from src.eupho_core.processing.consents import admit_processor
from src.eupho_core.processing.live_context import LiveContext, LiveLane
from src.eupho_core.processing.live_tasks import Attempt
from src.eupho_core.processing.registry import TASK_SERVICE
from src.eupho_core.processing.runtime import ProcessorRuntime
from src.eupho_core.server import create_app
from src.tenon_rpc import Frame, Link
from tests.support import DatabaseTest
from tests.test_auth import ACCOUNT, CREDENTIALS, bearer
from tests.test_raw_api import capture

NAME = "lab.sound.main"
MODULES = API_PREFIX + "/modules"
GRANTS = API_PREFIX + "/users/me/module-grants"
PAYLOAD = b"synthetic audio"


def metadata(data: bytes) -> Frame:
    return capture(data) | {
        "type": "audio",
        "media_type": "audio/mp4",
        "file_name": "sample.m4a",
        "format": None,
        "timezone": None,
    }


def candidate() -> DescribedProcessor:
    return DescribedProcessor(
        Binding(str(uuid7()), NAME, "2.0", "1.0.0"),
        parse_description(
            {
                "inputs": [
                    {
                        "type": "audio",
                        "unformatted": True,
                        "media_types": ["audio/mp4", "audio/wav"],
                    }
                ],
                "outputs": [{"type": "peak", "evidence": "computed"}],
                "formats": [],
            }
        ),
    )


def make_lane(db: Database, runtime: Path) -> LiveLane:
    entry = candidate()
    link = Link(asyncio.StreamReader())
    link.resources["runtime"] = str(runtime)
    link.refresh(
        {
            "service": "eupho.processor",
            "revision": 1,
            "bindings": [
                {
                    "id": entry.binding.id,
                    "provider": NAME,
                    "provider_version": entry.binding.provider_version,
                    "version": "2.0",
                }
            ],
        }
    )
    return LiveLane(
        db,
        link,
        entry,
        lambda: link.select("eupho.processor", NAME, "2.0") == entry.binding.id,
    )


def pipe_pair() -> tuple[Pipe, Pipe]:
    read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    return Pipe("p1", read_fd, False), Pipe("p1", write_fd, True)


def rpc(method: str, args: Frame, instance: str = "current") -> Frame:
    return {
        "service": TASK_SERVICE,
        "version": "4.0",
        "method": method,
        "caller": {"module": NAME, "instance": instance},
        "arguments": args,
    }


def started(ctx: LiveContext) -> Frame:
    ctx.started.set()
    return {"handle": ctx.handle}


class LiveCase(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        runtime = MagicMock(spec=ProcessorRuntime)
        app = create_app(
            self.db, AuthConfig(registration_enabled=True), runtime=runtime
        )
        self.client = self.enterContext(TestClient(app))
        portal = self.client.portal
        assert portal is not None
        self.portal = portal
        self.lane = portal.call(make_lane, self.db, self.base)
        entry = self.lane.entry
        admit_processor(self.db, entry, lambda: portal.call(self.lane.current))
        runtime.snapshot.return_value = {NAME: entry}
        runtime.lookup.return_value = (entry, self.lane.run)
        # TestClient 的事件循环负责绑定；线程中的收件和领取通过 LiveRun 复核。
        runtime.on_upload.return_value = self.lane.run.enqueue
        self.client.post(API_PREFIX + "/auth/register", json=ACCOUNT).raise_for_status()
        session = (
            self.client.post(API_PREFIX + "/auth/login", json=CREDENTIALS)
            .raise_for_status()
            .json()
        )
        self.headers = bearer(session["access_token"])

    def revision(self) -> str:
        (item,) = (
            self.client.get(MODULES, headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        return item["policy_revision"]

    def enable(self) -> None:
        self.client.put(
            f"{GRANTS}/{NAME}",
            headers=self.headers,
            json={
                "confirm_inputs": True,
                "base_policy_revision": self.revision(),
            },
        ).raise_for_status()

    def revoke(self) -> None:
        (grant,) = (
            self.client.get(GRANTS, headers=self.headers)
            .raise_for_status()
            .json()["grants"]
        )
        self.client.delete(
            f"{GRANTS}/{NAME}",
            headers=self.headers,
            params={"base_policy_revision": grant["policy_revision"]},
        ).raise_for_status()

    def upload(
        self, data: bytes = PAYLOAD, *, meta: Frame | None = None, status: int = 201
    ) -> str:
        source = metadata(data) if meta is None else meta
        path = f"{API_PREFIX}/raw-data/{source['id']}"
        reply = self.client.put(
            path,
            headers=self.headers,
            data={"metadata": json.dumps(source)},
            files={"file": ("sample.m4a", data)},
        )
        self.assertEqual(reply.status_code, status)
        return f"{API_PREFIX}/processing?raw_data_id={source['id']}&processor={NAME}&limit=1"

    def take(self) -> Attempt:
        attempt = self.lane.run.claim(self.db)
        assert attempt is not None
        return attempt

    def begin(self) -> Attempt:
        self.enable()
        self.upload()
        return self.take()

    def retry(self, old: Attempt) -> Attempt:
        path = f"{API_PREFIX}/processing"
        self.client.post(
            path,
            headers=self.headers,
            json={
                "request_id": str(uuid7()),
                "raw_data_id": str(old.task.raw_data_id),
                "processor": NAME,
                "policy_revision": self.revision(),
                "retry_processing_id": str(old.task.id),
            },
        ).raise_for_status()
        fresh = self.take()
        self.assertEqual(fresh.task.id, old.task.id)
        self.assertNotEqual(fresh.claim_id, old.claim_id)
        return fresh

    def context(self, attempt: Attempt) -> LiveContext:
        raw = self.lane.source(attempt)
        ctx = self.portal.call(LiveContext, self.lane, attempt, raw)
        self.lane.active = ctx
        self.addCleanup(self.portal.call, ctx.close)
        return ctx
