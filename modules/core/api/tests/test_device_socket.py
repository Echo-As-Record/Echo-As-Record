"""No deployed service: exercise synthetic device RPC over a temporary AF_UNIX socket."""

import asyncio
import base64
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from ear_api.device_http import Exchange
from ear_api.device_socket import SocketExchange, SocketExchangeError, socket_app
from ear_materials.originals import CHUNK_SIZE, OriginalRequest
from pydantic import SecretStr

from .test_device_http import NoAdminCalls

_BEARER = SecretStr("s" * 43)
_AUTH = {"authorization": "Bearer " + _BEARER.get_secret_value()}
_ORIGIN = "http://ear-device-exchange.local"
_ENDPOINT = "a" * 64
_TOKEN = "t" * 43
_ORIGINAL = "12345678-1234-4234-8234-123456789abc"


class FakeExchange(NoAdminCalls):
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.started = False
        self.closed = False
        self.canceled = asyncio.Event()

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    async def create_invitation(self, account, *, device_type="phone"):
        self.calls.append(("invite", account, device_type))
        if account == "slow":
            try:
                await asyncio.Future()
            finally:
                self.canceled.set()
        if account == "broken":
            raise RuntimeError("do not disclose any runtime detail")
        if account == "busy":
            raise SocketExchangeError("busy")
        return {"link": "ear-device-pair:?token=test", "expires_at": 123}

    async def redeem(self, token, endpoint_id, name):
        self.calls.append(("redeem", token, endpoint_id, name))
        return {"invite": "earlink-pair:synthetic", "device_id": "test-device"}

    async def list_materials(self, account, before):
        self.calls.append(("materials", account, before))
        row = {
            "id": "12345678-1234-4234-8234-123456789abc",
            "kind": "recording_audio",
            "media_type": "audio/mp4",
            "captured_at": "2025-01-01T00:00:00.000000Z",
            "ended_at": None,
            "size": 1234,
            "state": "accepted",
        }
        if account == "broken":
            row["payload"] = "must not leak"
        return {"items": [row], "next_before": None}

    async def originals(self, account, request):
        self.calls.append(("originals", account, request))
        if account in {"not_found", "conflict"}:
            raise SocketExchangeError(account)
        if account == "broken":
            return {"payload": "private"}
        if request.op == "delete":
            return {}
        if request.op == "chunk":
            n = request.length - (account == "short")
            return {"data": base64.b64encode(b"s" * n).decode("ascii")}
        item = {
            "id": _ORIGINAL,
            "source": "desktop:desktop_" + "f" * 32,
            "kind": "recording_audio",
            "version": 1,
            "media_type": "audio/mp4",
            "captured_at": "2026-01-01T00:00:00Z",
            "ended_at": None,
            "size": CHUNK_SIZE + 1,
            "state": "accepted",
        }
        if request.op == "list":
            return {"items": [item], "next_before": None}
        return item

    async def list_devices(self, account):
        self.calls.append(("list", account))
        row = {"device_id": "test-device", "endpoint_id": _ENDPOINT, "name": "手机", "paired_at": 3}
        if account == "desktop":
            return [row | {"device_id": "desktop_" + "f" * 32, "device_type": "desktop"}]
        if account == "invalid_type":
            return [row | {"device_type": "tablet"}]
        if account == "oversize":
            # Individually valid fields, but serialized aggregate exceeds the byte limit.
            return [row | {"device_id": str(i), "name": "耳" * 64} for i in range(512)]
        return [row]

    async def revoke(self, account, device_id):
        self.calls.append(("revoke", account, device_id))
        return device_id == "test-device"


@asynccontextmanager
async def run_uds(path: Path, fake: Exchange, *, timeout: float = 1.0, listener_ready=None):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(16)
        server = uvicorn.Server(
            uvicorn.Config(
                socket_app(fake, bearer=_BEARER, timeout=timeout, listener_ready=listener_ready),
                access_log=False,
                log_config=None,
                lifespan="on",
                proxy_headers=False,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(3):
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.01)
            yield
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=3)


def test_real_uds_round_trip_and_owner_guard(tmp_path):
    async def test():
        path = tmp_path / "dx.sock"
        fake = FakeExchange()
        proxy = SocketExchange(path, bearer=_BEARER)
        await proxy.start()  # The path does not exist; start and close never open it.
        with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
            await proxy.list_devices("alice")
        async with run_uds(path, fake):
            assert fake.started
            assert (await proxy.create_invitation("alice"))["expires_at"] == 123
            assert (await proxy.create_invitation("alice", device_type="desktop"))[
                "expires_at"
            ] == 123
            with pytest.raises(SocketExchangeError, match="invalid_request"):
                await proxy.create_invitation("alice", device_type="laptop")
            assert await proxy.redeem(_TOKEN, _ENDPOINT, "手机") == {
                "invite": "earlink-pair:synthetic",
                "device_id": "test-device",
            }
            assert (await proxy.list_devices("alice"))[0]["paired_at"] == 3
            assert (await proxy.list_devices("desktop"))[0]["device_type"] == "desktop"
            with pytest.raises(SocketExchangeError, match="unavailable"):
                await proxy.list_devices("invalid_type")
            assert (await proxy.list_materials("alice", 75))["items"][0]["size"] == 1234
            with pytest.raises(SocketExchangeError, match="unavailable"):
                await proxy.list_materials("broken", None)
            with pytest.raises(SocketExchangeError, match="invalid_request"):
                await proxy.list_materials("alice", True)
            assert not await proxy.revoke("alice", "absent")
            assert await proxy.revoke("alice", "test-device")
            wrong_uid = SocketExchange(path, bearer=_BEARER, expected_uid=os.geteuid() + 1)
            await wrong_uid.start()
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await wrong_uid.list_devices("alice")
            alias = tmp_path / "alias.sock"
            alias.symlink_to(path)
            symlink = SocketExchange(alias, bearer=_BEARER)
            await symlink.start()
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await symlink.list_devices("alice")
            path.chmod(0o666)
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.list_devices("alice")
            path.chmod(0o600)
            await proxy.close()
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.list_devices("alice")
        assert fake.closed
        assert fake.calls == [
            ("invite", "alice", "phone"),
            ("invite", "alice", "desktop"),
            ("redeem", _TOKEN, _ENDPOINT, "手机"),
            ("list", "alice"),
            ("list", "desktop"),
            ("list", "invalid_type"),
            ("materials", "alice", 75),
            ("materials", "broken", None),
            ("revoke", "alice", "absent"),
            ("revoke", "alice", "test-device"),
        ]

    asyncio.run(test())


def test_real_uds_rejects_wrong_auth_body_route_and_cleans_errors(tmp_path):
    async def test():
        path = tmp_path / "dx.sock"
        fake = FakeExchange()
        async with run_uds(path, fake, timeout=0.1):
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)),
                base_url=_ORIGIN,
            ) as client:
                p = "/device-rpc/v1/invite"
                assert (await client.post(p, json={"account": "alice"})).status_code == 401
                assert (
                    await client.post(p, headers={"authorization": "Bearer x"}, json={})
                ).status_code == 401
                assert (await client.get(p, headers=_AUTH)).status_code == 404
                assert (await client.post(p + "?", headers=_AUTH, json={})).status_code == 422
                assert (await client.post(p + "?a=1", headers=_AUTH, json={})).status_code == 404
                assert (
                    await client.post("/device-rpc/v1/%69nvite", headers=_AUTH, json={})
                ).status_code == 404
                assert (
                    await client.post(p, headers=_AUTH | {"host": "public.test"}, json={})
                ).status_code == 404
                assert (
                    await client.post(p, headers=_AUTH, json={"account": "alice", "role": "admin"})
                ).status_code == 422
                for invalid in (None, "tablet", True, ["desktop"]):
                    result = await client.post(
                        p, headers=_AUTH, json={"account": "alice", "device_type": invalid}
                    )
                    assert result.status_code == 422
                json_headers = _AUTH | {"content-type": "application/json"}
                assert (
                    await client.post(
                        p, headers=json_headers, content=b'{"account":"a","account":"b"}'
                    )
                ).status_code == 422
                assert (
                    await client.post(p, headers=json_headers, content=b"x" * 4097)
                ).status_code == 422
                assert fake.calls == []
            proxy = SocketExchange(path, bearer=_BEARER.get_secret_value())
            await proxy.start()
            with pytest.raises(SocketExchangeError, match=r"^busy$"):
                await proxy.create_invitation("busy")
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.create_invitation("broken")
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.create_invitation("slow")
            assert fake.canceled.is_set()
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.list_devices("oversize")

    asyncio.run(test())


def test_tcp_scope_denied_even_with_correct_bearer():
    async def test():
        fake = FakeExchange()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=socket_app(fake, bearer=_BEARER)),
            base_url=_ORIGIN,
        ) as client:
            response = await client.post(
                "/device-rpc/v1/list", headers=_AUTH, json={"account": "alice"}
            )
        assert response.status_code == 404
        assert not fake.calls

    asyncio.run(test())


def test_private_ready_checks_only_local_listener(tmp_path):
    async def run():
        path = tmp_path / "worker.sock"
        fake = FakeExchange()
        alive = False
        proxy = SocketExchange(path, bearer=_BEARER)
        await proxy.start()
        async with run_uds(path, fake, listener_ready=lambda: alive):
            with pytest.raises(SocketExchangeError, match="unavailable"):
                await proxy.require_ready()
            alive = True
            await proxy.require_ready()
            # Readiness is not retention authority. No adapter means unknown,
            # including on a healthy authenticated managed-worker socket.
            ticket = {
                "logical": "alice",
                "physical": "alice",
                "revision": 1,
                "directory_id": [1, 2],
            }
            for op in ("capture", "absent", "remove"):
                args = ticket if op == "capture" else ticket | {"proof": "a" * 64}
                with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                    await proxy._request(op, args)
            assert not fake.calls  # Fake also refuses all public diagnostics.
        await proxy.close()

    asyncio.run(run())


def test_originals_account_rpc_and_bounded_chunk(tmp_path):
    async def test():
        path = tmp_path / "dx.sock"
        fake = FakeExchange()
        proxy = SocketExchange(path, bearer=_BEARER)
        await proxy.start()
        page = OriginalRequest(
            op="list",
            source="desktop:desktop_" + "f" * 32,
            limit=1,
            since="2026-01-01T08:00:00+08:00",
            until="2026-01-01T00:00:01Z",
        )
        detail = OriginalRequest(op="detail", id=_ORIGINAL)
        chunk = OriginalRequest(op="chunk", id=_ORIGINAL, offset=1, length=CHUNK_SIZE)
        delete = OriginalRequest(op="delete", id=_ORIGINAL)
        async with run_uds(path, fake):
            item = await proxy.originals("alice", detail)
            assert item["id"] == _ORIGINAL
            assert await proxy.originals("alice", page) == {"items": [item], "next_before": None}
            data = await proxy.originals("alice", chunk)
            assert base64.b64decode(data["data"], validate=True) == b"s" * CHUNK_SIZE
            assert await proxy.originals("alice", delete) == {}
            assert fake.calls == [("originals", "alice", r) for r in [detail, page, chunk, delete]]
            for code in ("not_found", "conflict"):
                with pytest.raises(SocketExchangeError, match=f"^{code}$"):
                    await proxy.originals(code, delete)
            for account, req in [
                ("short", chunk),
                ("broken", delete),
                ("broken", page),
                ("alice", detail.model_copy(update={"id": "0" + _ORIGINAL[1:]})),
                ("alice", page.model_copy(update={"source": "phone:other"})),
                ("alice", OriginalRequest(op="list", since="2026-01-01T00:00:00.000001Z")),
                ("alice", OriginalRequest(op="list", until="2026-01-01T00:00:00Z")),
            ]:
                with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                    await proxy.originals(account, req)
            with pytest.raises(SocketExchangeError, match=r"^invalid_request$"):
                await proxy.originals("../other", delete)
            with pytest.raises(SocketExchangeError, match=r"^invalid_request$"):
                await proxy.originals("alice", chunk.model_copy(update={"length": CHUNK_SIZE + 1}))
        await proxy.close()

    asyncio.run(test())


def test_originals_private_rpc_rejects_invalid_envelopes_before_dispatch(tmp_path):
    async def test():
        path = tmp_path / "dx.sock"
        fake = FakeExchange()
        async with (
            run_uds(path, fake),
            httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)), base_url=_ORIGIN
            ) as client,
        ):
            route = "/device-rpc/v1/originals"
            delete = {"op": "delete", "id": _ORIGINAL}
            body = {"account": "alice", "request": delete}
            assert (await client.post(route, json=body)).status_code == 401
            for invalid in [
                body | {"account": "../alice"},
                body | {"sources": ["phone:other"]},
                body | {"request": [delete]},
                body | {"request": delete | {"account": "bob"}},
                body | {"request": delete | {"op": "remove"}},
                body | {"request": delete | {"path": "/private"}},
                body | {"request": delete | {"op": "chunk", "length": True}},
                body | {"request": delete | {"op": "chunk", "length": CHUNK_SIZE + 1}},
            ]:
                response = await client.post(route, headers=_AUTH, json=invalid)
                assert response.status_code == 422 and response.json() == {
                    "code": "invalid_request"
                }
            assert not fake.calls
            response = await client.post(route, headers=_AUTH, json=body | {"account": "broken"})
            assert response.status_code == 503 and response.json() == {"code": "unavailable"}

    asyncio.run(test())
