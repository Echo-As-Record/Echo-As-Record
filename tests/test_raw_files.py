"""真实隔离库、HTTP 网关和非阻塞 SDK Pipe；这里只替代宿主控制面的交付。"""

import asyncio
import hashlib
import os
import time
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, patch
from uuid import uuid7

from tenon_sdk import Pipe

from src.eupho_core.modules.models import AppCall, Object
from src.tenon_rpc import Rejected
from tests.test_apps import NAME, AppCase, request, rpc, sample
from tests.test_auth import admin_headers
from tests.test_raw_api import ROOT, SAMPLE, UploadCase, capture


class RangeTest(UploadCase):
    def test_complete_open_ended_suffix_and_clamped(self) -> None:
        self.put(self.data).raise_for_status()
        path = self.path + "/file"
        full = self.client.get(path, headers=self.headers)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers["Accept-Ranges"], "bytes")
        self.assertNotIn("Content-Range", full.headers)
        for value, start, stop in (
            ("bytes=0-0", 0, 1),
            ("bytes=7-12", 7, 13),
            ("BYTES=0007-", 7, len(SAMPLE)),
            ("bytes=-4", len(SAMPLE) - 4, len(SAMPLE)),
            ("bytes=1-99", 1, len(SAMPLE)),
            ("bytes=-" + "9" * 5000, 0, len(SAMPLE)),
        ):
            with self.subTest(value=value[:32]):
                result = self.client.get(path, headers=self.headers | {"Range": value})
                self.assertEqual(result.status_code, 206)
                self.assertEqual(result.content, SAMPLE[start:stop])
                self.assertEqual(int(result.headers["Content-Length"]), stop - start)
                self.assertEqual(
                    result.headers["Content-Range"],
                    f"bytes {start}-{stop - 1}/{len(SAMPLE)}",
                )
                for header in (
                    "Accept-Ranges",
                    "Content-Type",
                    "Content-Disposition",
                    "Content-Security-Policy",
                    "X-Content-Type-Options",
                    "Cache-Control",
                ):
                    self.assertEqual(result.headers[header], full.headers[header])
        stale = self.client.get(
            path, headers=self.headers | {"Range": "bytes=2-", "If-Range": '"old"'}
        )
        self.assertEqual((stale.status_code, stale.content), (200, SAMPLE))

    def test_invalid_ranges_are_private_and_never_send_bytes(self) -> None:
        self.put(self.data).raise_for_status()
        path = self.path + "/file"
        values = (
            "",
            "bytes=-",
            "bytes=-0",
            "bytes=2-1",
            f"bytes={len(SAMPLE)}-",
            "bytes=0-1,4-6",
            "items=1-2",
            "bytes=1 - 2",
            "bytes=+1-",
            "bytes=4--7",
            "bytes=" + "9" * 5000 + "-",
        )
        for headers in [[("Range", v)] for v in values] + [
            [("Range", "bytes=1-"), ("Range", "bytes=2-")]
        ]:
            result = self.client.get(path, headers=[*self.headers.items(), *headers])
            self.assertEqual(result.status_code, 416)
            self.assertEqual(result.headers["Content-Range"], f"bytes */{len(SAMPLE)}")
            self.assertEqual(result.headers["Accept-Ranges"], "bytes")
            self.assertEqual(result.headers["content-type"], "application/problem+json")
            self.assertTrue(result.json()["type"].endswith("/range-not-satisfiable"))
        other = admin_headers(self.db, self.client)
        for auth, code in (({}, 401), (other, 404)):
            bad = self.client.get(path, headers=auth | {"Range": "bytes=-0"})
            self.assertEqual(bad.status_code, code)
            self.assertNotIn("Content-Range", bad.headers)
        # 即使损坏的字节不在范围内，也不能给出有效的部分回执。
        (self.db.directory / f"1-{self.data['id']}").write_bytes(SAMPLE[:-1] + b"!")
        broken = self.client.get(path, headers=self.headers | {"Range": "bytes=0-1"})
        self.assertEqual(broken.status_code, 500)

    def test_empty_file_has_no_satisfiable_range(self) -> None:
        empty = capture(b"")
        self.put(empty, b"").raise_for_status()
        path = f"{ROOT}/{empty['id']}/file"
        self.assertEqual(self.client.get(path, headers=self.headers).content, b"")
        for value in ("bytes=0-", "bytes=-1"):
            result = self.client.get(path, headers=self.headers | {"Range": value})
            self.assertEqual(result.status_code, 416)
            self.assertEqual(result.headers["Content-Range"], "bytes */0")


def app_capture(content: bytes) -> Object:
    metadata = capture(content)
    for key in ("source_type", "source_id", "capture_device_id"):
        del metadata[key]
    return metadata


def pair() -> tuple[Pipe, Pipe]:
    reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    return Pipe("one", reader, False), Pipe("one", writer, True)


def callback(envelope: Object, method: str, params: Object) -> Object:
    args = {
        "user_context": envelope["user_context"],
        "request": {"pipe_id": "one", **params},
    }
    return rpc(method, args) | {"version": "3.2"}


class RawPipeTest(AppCase):
    def setUp(self) -> None:
        super().setUp()
        data = sample()
        permissions = ["raw_data.read_content", "raw_data.create"]
        data["requested_permissions"].extend(permissions)
        data["exports"]["download"] = {"permissions": permissions[:1]}
        data["exports"]["upload"] = {"permissions": permissions[1:]}
        self.connect(data)
        self.app = self.change(self.entry(), True, permissions)
        self.accept = AsyncMock()
        self.enterContext(patch.object(self.link, "accept_pipe", self.accept))

    def forward(
        self, method: str, exercise: Callable[[Object], Awaitable[None]]
    ) -> None:
        async def invoke(
            _binding: str, _method: str, args: Object, **_kwargs: object
        ) -> Object:
            async with asyncio.timeout(5):
                await exercise(args)
            return {"status": 200, "body": {}}

        self.transport.side_effect = invoke
        call = AppCall.model_validate(request(self.app) | {"method": method})
        self.assertEqual(
            self.portal.call(self.gateway.forward, 1, self.token(), call), (200, {})
        )
        self.assertFalse(self.gateway.contexts)
        self.assertFalse(list(self.db.directory.glob(".incoming-*")))

    def accepted(self, direction: str) -> None:
        self.accept.assert_awaited_with(
            "one",
            caller={"module": NAME, "instance": "runtime"},
            service="eupho.context",
            version="3.2",
            direction=direction,
        )

    async def rejected(self, params: Object, reason: str) -> None:
        with self.assertRaises(Rejected) as error:
            await self.gateway.callback(params)
        self.assertEqual(error.exception.kind, reason)

    def test_download_verifies_identity_permissions_and_range(self) -> None:
        content = bytes(range(256)) * 5000
        raw = capture(content)
        self.put(raw, content).raise_for_status()

        async def exercise(args: Object) -> None:
            params = {"raw_data_id": raw["id"], "range": "bytes=17-"}
            read = callback(args, "open_raw_data", params)
            for version in ("3.0", "3.1"):
                await self.rejected(read | {"version": version}, "permission-denied")
            await self.rejected(callback(args, "put_raw_data", {}), "permission-denied")
            await self.rejected(
                callback(args, "open_raw_data", params | {"user_id": 2}),
                "invalid-input",
            )
            self.accept.assert_not_awaited()
            reader, writer = pair()
            with reader, writer:
                self.accept.return_value = writer
                job = asyncio.create_task(self.gateway.callback(read))
                actual = bytearray()
                while chunk := await reader.read(5000):
                    actual.extend(chunk)
                self.assertEqual(actual, content[17:])
                self.assertEqual(
                    await job,
                    {
                        "raw_data_id": raw["id"],
                        "offset": 17,
                        "file_size_bytes": len(content),
                        "size": len(actual),
                        "sha256": hashlib.sha256(actual).hexdigest(),
                    },
                )
            self.accepted("receive")
            await self.rejected(
                read | {"caller": {"module": NAME, "instance": "another"}},
                "permission-denied",
            )
            self.accept.assert_awaited_once()
            for patch_request, reason in (
                ({"range": "bytes=0-1,8-"}, "range-not-satisfiable"),
                ({"raw_data_id": str(uuid7())}, "not-found"),
            ):
                reader, writer = pair()
                with reader, writer:
                    self.accept.return_value = writer
                    await self.rejected(
                        callback(args, "open_raw_data", params | patch_request), reason
                    )
                    self.assertEqual(await reader.read(1), b"")

        self.forward("download", exercise)

    def test_upload_validates_every_byte_and_derives_immutable_origin(self) -> None:
        metadata = app_capture(SAMPLE)
        empty = app_capture(b"")

        async def exercise(args: Object) -> None:
            for key in (
                "source_type",
                "source_id",
                "capture_device_id",
                "user_id",
                "uploaded_at",
                "path",
            ):
                await self.rejected(
                    callback(
                        args, "put_raw_data", {"metadata": metadata | {key: None}}
                    ),
                    "invalid-input",
                )
            self.accept.assert_not_awaited()

            async def send(data: Object, body: bytes) -> Object:
                reader, writer = pair()
                with reader:
                    self.accept.return_value = reader
                    with writer:
                        await writer.write(body)
                    return await self.gateway.callback(
                        callback(args, "put_raw_data", {"metadata": data})
                    )

            for content, reason in (
                (SAMPLE[:-1], "file-size-mismatch"),
                (SAMPLE + b"!", "file-size-mismatch"),
                (SAMPLE.upper().replace(b"1", b"2"), "sha256-mismatch"),
            ):
                with self.assertRaises(Rejected) as exc:
                    await send(metadata, content)
                self.assertEqual(exc.exception.kind, reason)
            receipt = await send(metadata, SAMPLE)
            self.accepted("send")
            self.assertEqual(await send(metadata, SAMPLE), receipt)
            self.assertEqual((await send(empty, b""))["file_size_bytes"], 0)
            with self.assertRaises(Rejected) as exc:
                await send(metadata | {"type": "audio"}, SAMPLE)
            self.assertEqual(exc.exception.kind, "raw-data-conflict")
            self.assertNotIn(args["subject"], str(receipt))

        self.forward("upload", exercise)
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM raw_data").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["source_id"], rows[1]["source_id"])
            self.assertEqual(rows[0]["source_id"], rows[0]["capture_device_id"])
            self.assertEqual(rows[0]["source_type"], "app")
            self.assertEqual(rows[0]["source_id"].version, 7)
            subject = conn.execute(
                "SELECT subject FROM app_access WHERE user_id=1"
            ).fetchone()
            assert subject is not None
            self.assertNotEqual(rows[0]["source_id"], subject["subject"])
        self.assertEqual(
            len(
                self.client.get("/api/dev0-3/records", headers=self.headers).json()[
                    "items"
                ]
            ),
            2,
        )

    def test_upload_enforces_limit_before_accept_and_during_stream(self) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE admin_settings SET max_upload_bytes=1")

        async def exercise(args: Object) -> None:
            await self.rejected(
                callback(args, "put_raw_data", {"metadata": app_capture(SAMPLE)}),
                "content-too-large",
            )
            self.accept.assert_not_awaited()
            reader, writer = pair()
            with reader:
                self.accept.return_value = reader
                with writer:
                    await writer.write(b"12")
                await self.rejected(
                    callback(args, "put_raw_data", {"metadata": app_capture(b"1")}),
                    "content-too-large",
                )

        self.forward("upload", exercise)

    def test_revocation_while_reader_stalled_closes_pipe(self) -> None:
        content = b"a" * (2 * 1024 * 1024)
        raw = capture(content)
        self.put(raw, content).raise_for_status()

        async def exercise(args: Object) -> None:
            reader, writer = pair()
            with reader, writer:
                self.accept.return_value = writer
                read = callback(args, "open_raw_data", {"raw_data_id": raw["id"]})
                job = asyncio.create_task(self.gateway.callback(read))
                self.assertEqual(await reader.read(1), b"a")
                await self.rejected(read, "overloaded")
                await asyncio.to_thread(self.change, self.app, True, [])
                with self.assertRaises(Rejected) as exc:
                    await asyncio.wait_for(job, 2)
                self.assertEqual(exc.exception.kind, "permission-denied")
                buffered = 0
                while chunk := await reader.read(65536):
                    buffered += len(chunk)
                self.assertLess(buffered, len(content) - 1)

        self.forward("download", exercise)

    def test_timeout_and_parent_exit_discard_unfinished_uploads(self) -> None:
        jobs: list[asyncio.Task[Object]] = []
        peers: list[Pipe] = []

        async def exercise(args: Object) -> None:
            reader, writer = pair()
            peers.extend((reader, writer))
            self.accept.return_value = reader
            if not jobs:
                self.gateway.contexts[args["user_context"]].deadline = (
                    time.monotonic() + 0.3
                )
            put = callback(args, "put_raw_data", {"metadata": app_capture(SAMPLE)})
            job = asyncio.create_task(self.gateway.callback(put))
            jobs.append(job)
            await writer.write(SAMPLE)  # 保持写端打开；仅长度符合并不等于 EOF。
            while not list(self.db.directory.glob(".incoming-*")):
                await asyncio.sleep(0.005)
            if len(jobs) == 1:
                with self.assertRaises(Rejected) as exc:
                    await job
                self.assertIn(exc.exception.kind, {"interrupted", "permission-denied"})
            # 第二次不等待 callback，故意提前结束父调用。

        async def cleanup() -> None:
            try:
                await asyncio.gather(*jobs, return_exceptions=True)
                for writer in peers[1::2]:
                    with self.assertRaises(BrokenPipeError):
                        await writer.write(b"!")
            finally:
                for peer in peers:
                    peer.close()

        try:
            self.forward("upload", exercise)
            self.forward("upload", exercise)
            self.assertTrue(jobs[-1].done())
        finally:
            self.portal.call(cleanup)
        self.assertEqual(
            self.client.get(ROOT, headers=self.headers).json()["items"], []
        )
