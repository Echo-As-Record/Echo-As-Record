"""Enrollment and intake without deployment or real account data."""

import asyncio
import base64
import errno
import gzip
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from ear_contracts.source_material import Material
from ear_device_exchange import DeviceExchange, ExchangeError
from ear_device_exchange.wire import parse_submission
from ear_materials import Inbox, Route

_PEER = "a" * 64
_OTHER = "b" * 64


class FakeSDK:
    def __init__(self) -> None:
        self.trust: set[str] = set()
        self.issued = 0

    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass

    def create_invite(self, expires_in: float) -> str:
        assert 0 < expires_in <= 120
        self.issued += 1
        return f"earlink-pair:synthetic-{self.issued}"

    def peers(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(endpoint_id=peer) for peer in self.trust]

    def remove_peer(self, peer: str) -> None:
        self.trust.discard(peer)


def private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def make_exchange(tmp_path: Path, **kwargs):
    account = private(tmp_path / "materials")
    inbox = Inbox(account)

    def route(subject: str, source: str, material: Material) -> tuple[Inbox, Route]:
        assert subject == "alice"
        assert source.startswith(("phone:", "desktop:"))
        return inbox, Route(
            source=source,
            kind=material.kind,
            versions=(1,),
            target="archive" if material.kind == "recording_context" else "audio",
            max_bytes=4096,
        )

    return DeviceExchange(
        tmp_path / "exchange", origin="https://ear.example.invalid", resolve_route=route, **kwargs
    ), inbox


def args(name: str, body: bytes, *, context: bool = False, identifier: str | None = None) -> dict:
    return {
        "material": {
            "kind": "recording_context" if context else "recording_audio",
            "version": 1,
            "material_id": identifier or ("context-1" if context else "audio-1"),
            "captured_at": "2026-01-02T00:00:00Z",
            "ended_at": "2026-01-02T00:00:01Z",
            "media_type": "application/gzip" if context else "audio/mp4",
            "capture_id": "segment-1",
        },
        "attachment": {"name": name, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()},
    }


async def token_for(
    exchange: DeviceExchange, account: str = "alice", *, device_type: str = "phone"
) -> str:
    parsed = urlsplit(
        str((await exchange.create_invitation(account, device_type=device_type))["link"])
    )
    assert parsed.scheme == "ear-device-pair"
    query = parse_qs(parsed.query)
    assert query["origin"] == ["https://ear.example.invalid"]
    return query["token"][0]


async def enroll(exchange: DeviceExchange, fake: FakeSDK) -> str:
    device_id = (await exchange.redeem(await token_for(exchange), _PEER, "Synthetic device"))[
        "device_id"
    ]
    assert await exchange.approve(SimpleNamespace(endpoint_id=_PEER))
    fake.trust.add(_PEER)
    return device_id


def stage(exchange: DeviceExchange, payload: dict, body: bytes) -> Path:
    item = parse_submission(payload).attachment
    grant = exchange.file_started(_PEER, SimpleNamespace(**payload["attachment"], id=item.id))
    path = exchange.state_dir / "incoming" / _PEER / item.id / "files" / item.name
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    exchange.file_finished(grant)
    return path


def test_invitation_one_use_identity_and_expiry(tmp_path, monkeypatch):
    from ear_device_exchange import sdk, service

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    ticks = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        service, "time", SimpleNamespace(monotonic=lambda: ticks.now, time=time.time)
    )
    exchange, _ = make_exchange(tmp_path)

    async def run():
        await exchange.start()
        try:
            first, second = await token_for(exchange), await token_for(exchange)
            first_id = (await exchange.redeem(first, _PEER, "Phone"))["device_id"]
            assert await exchange.list_devices("alice") == []
            with pytest.raises(ExchangeError, match="busy"):
                await exchange.redeem(second, _OTHER, "Second")
            assert fake.issued == 1
            assert not await exchange.approve(SimpleNamespace(endpoint_id=_OTHER))
            assert await exchange.list_devices("alice") == []
            with pytest.raises(ExchangeError, match="invalid_invitation"):
                await exchange.redeem(first, _PEER, "Phone")
            second_id = (await exchange.redeem(second, _OTHER, "Second"))["device_id"]
            assert second_id != first_id
            ticks.now += 121
            assert not await exchange.approve(SimpleNamespace(endpoint_id=_OTHER))
            third = await token_for(exchange)
            ticks.now += 301
            with pytest.raises(ExchangeError, match="invalid_invitation"):
                await exchange.redeem(third, _PEER, "Phone")
            assert await exchange.list_devices("alice") == []
        finally:
            await exchange.close()

    asyncio.run(run())


def test_context_commit_replay_conflict_and_revoke_after_restart(tmp_path, monkeypatch):
    from ear_device_exchange import sdk

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    exchange, inbox = make_exchange(tmp_path)
    audio_bytes = b"synthetic-audio-placeholder"
    context_bytes = gzip.compress(b'{"type":"baseline"}\n')
    audio = args("audio.m4a", audio_bytes)
    context = args("capture.jsonl.gz", context_bytes, context=True)

    async def run():
        await exchange.start()
        try:
            device_id = await enroll(exchange, fake)
            assert re.fullmatch(r"[0-9a-f]{32}", device_id)
            assert (await exchange.list_devices("alice"))[0]["device_type"] == "phone"
            assert await exchange.list_devices("bob") == []
            assert not await exchange.revoke("bob", device_id)
            with pytest.raises(ExchangeError, match="forbidden"):
                await exchange.redeem(await token_for(exchange, "bob"), _PEER, "Same key")
            item = parse_submission(audio).attachment
            with pytest.raises(ExchangeError, match="not_prepared"):
                exchange.file_started(_PEER, SimpleNamespace(**audio["attachment"], id=item.id))
            assert await exchange.submit(_PEER, audio) == {"error": "not_prepared"}
            assert await exchange.prepare(_PEER, audio) == {"upload_required": True}
            assert await exchange.submit(_PEER, audio) == {"error": "missing_attachment"}
            wrong = args("audio.m4a", b"different")
            assert await exchange.prepare(_PEER, wrong) == {"error": "conflict"}
            path = stage(exchange, audio, audio_bytes)
            audio_receipt = await exchange.submit(_PEER, audio)
            assert audio_receipt["state"] == "accepted"
            assert not path.exists()

            assert await exchange.prepare(_PEER, context) == {"upload_required": True}
            path = stage(exchange, context, context_bytes)
            context_receipt = await exchange.submit(_PEER, context)
            assert context_receipt["state"] == "dispatched"
            assert context_receipt["id"] != audio_receipt["id"]
            assert not path.exists()
            assert (
                inbox.deliver_once("archive", lambda *_: pytest.fail("archive cannot be queued"))
                == "idle"
            )
            with closing(sqlite3.connect(inbox.root / "materials.sqlite3")) as db:
                archived = db.execute(
                    "SELECT payload FROM materials_v1 WHERE id=?", (context_receipt["id"],)
                ).fetchone()
                assert archived == (context_bytes,)

            await exchange.close()
            await exchange.start()
            assert (await exchange.list_devices("alice"))[0]["device_id"] == device_id
            assert await exchange.prepare(_PEER, context) == {
                "upload_required": False,
                "receipt": {**context_receipt, "duplicate": True},
            }
            assert await exchange.submit(_PEER, audio) == {**audio_receipt, "duplicate": True}
            assert await exchange.prepare(_PEER, wrong) == {"error": "conflict"}
            assert await exchange.revoke("alice", device_id)
            fake.trust.add(_PEER)  # A stale SDK trust row does not grant application access.
            assert await exchange.prepare(_PEER, audio) == {"error": "forbidden"}
            await exchange.close()
            await exchange.start()
            assert await exchange.list_devices("alice") == []
            assert await exchange.submit(_PEER, audio) == {"error": "forbidden"}
        finally:
            await exchange.close()

    asyncio.run(run())


def test_only_verified_final_rename_can_use_partial(tmp_path):
    from ear_device_exchange.sdk import _verified_partial

    partial = tmp_path / "data.part"
    partial.write_bytes(b"abc")
    final = private(tmp_path / "files") / "audio.m4a"
    error = OSError(errno.EXDEV, "rename", str(partial), None, str(final))
    assert _verified_partial(error, tmp_path, final.name, 3) == partial
    for failure in (
        OSError(errno.EACCES, "denied", str(partial), None, str(final)),
        OSError(errno.EXDEV, "rename", str(tmp_path / "metadata.tmp"), None, str(final)),
        OSError(errno.EXDEV, "rename", str(partial), None, str(final) + "x"),
    ):
        with pytest.raises(OSError) as caught:
            _verified_partial(failure, tmp_path, final.name, 3)
        assert caught.value is failure
    with pytest.raises(OSError):
        _verified_partial(error, tmp_path, final.name, 4)
    final.write_bytes(b"abc")
    with pytest.raises(OSError):
        _verified_partial(error, tmp_path, final.name, 3)
    final.unlink()
    (tmp_path / "alias").hardlink_to(partial)
    with pytest.raises(OSError):
        _verified_partial(error, tmp_path, final.name, 3)


def test_partial_requires_current_transfer_and_digest(tmp_path, monkeypatch):
    from ear_device_exchange import sdk

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    exchange, inbox = make_exchange(tmp_path)
    payload = args("audio.m4a", b"abc")
    item = parse_submission(payload).attachment
    info = SimpleNamespace(**payload["attachment"], id=item.id)

    async def run():
        await exchange.start()
        try:
            await enroll(exchange, fake)
            assert await exchange.prepare(_PEER, payload) == {"upload_required": True}
            folder = exchange.state_dir / "incoming" / _PEER / item.id
            folder.mkdir(parents=True)
            (folder / "data.part").write_bytes(b"abc")
            assert await exchange.submit(_PEER, payload) == {"error": "missing_attachment"}
            grant = exchange.file_started(_PEER, info)
            grant.verified_partial = True
            exchange.file_finished(grant)
            grant = exchange.file_started(_PEER, info)
            assert not grant.verified_partial
            grant.verified_partial = True
            exchange.file_finished(grant)
            (folder / "data.part").write_bytes(b"xyz")
            assert await exchange.submit(_PEER, payload) == {"error": "invalid_request"}
            assert inbox.high_watermark() == 0
        finally:
            await exchange.close()

    asyncio.run(run())


@pytest.mark.parametrize("restricted", [False, True])
def test_real_iroh_loopback_pair_and_upload(tmp_path, monkeypatch, restricted):
    if restricted:
        replace = Path.replace

        def confined(path, target):
            if path.parent != target.parent:
                raise OSError(errno.EXDEV, "cross-directory rename", str(path), None, str(target))
            return replace(path, target)

        monkeypatch.setattr(Path, "replace", confined)

    iroh = pytest.importorskip("iroh")
    pytest.importorskip("earlink")
    from earlink.transfer import send_file  # pyright: ignore[reportMissingImports]
    from earlink.wire import (  # pyright: ignore[reportMissingImports]
        DATA_ALPN,
        PAIR_ALPN,
        read_frame,
        write_frame,
    )

    exchange, inbox = make_exchange(tmp_path, bind="127.0.0.1:0")
    audio_path = tmp_path / "audio.m4a"
    audio_body = b"synthetic audio bytes; this test stops at material intake"
    audio_path.write_bytes(audio_body)
    context_path = tmp_path / "context.jsonl.gz"
    context_body = gzip.compress(b'{"type":"baseline","context":{}}\n')
    context_path.write_bytes(context_body)

    async def run():
        await exchange.start()
        phone = None
        try:
            async with asyncio.timeout(25):
                assert await exchange.check_admin_settings() == {
                    "service": "running",
                    "origin": exchange.origin,
                    "relay": "disabled",
                    "admission": "not_applicable",
                    "end_to_end": "not_tested",
                }
                phone = await iroh.Endpoint.bind(
                    iroh.EndpointOptions(
                        preset=iroh.preset_minimal(),
                        relay_mode=iroh.RelayMode.disabled(),
                        bind_addr="127.0.0.1:0",
                    )
                )
                redeemed = await exchange.redeem(
                    await token_for(exchange), str(phone.id()), "Synthetic phone"
                )
                invite = redeemed["invite"].removeprefix("earlink-pair:")
                descriptor = json.loads(base64.urlsafe_b64decode(invite + "=" * (-len(invite) % 4)))
                assert descriptor["relay"] == ""
                direct = [a for a in descriptor["addrs"] if a.startswith("127.0.0.1:")]
                assert direct
                addr = iroh.EndpointAddr(
                    iroh.EndpointId.from_string(descriptor["id"]), None, direct
                )
                pair = await phone.connect(addr, PAIR_ALPN)
                handshake = await pair.open_bi()
                await write_frame(
                    handshake.send(),
                    {"type": "pair", "invite": descriptor["invite"], "name": "Phone"},
                )
                assert (await read_frame(handshake.recv()))["type"] == "paired"
                pair.close(0, b"paired")
                conn = await phone.connect(addr, DATA_ALPN)
                control = await conn.open_bi()
                await write_frame(control.send(), {"type": "hello"})
                assert (await read_frame(control.recv()))["type"] == "hello"

                async def command(action, payload):
                    await write_frame(
                        control.send(),
                        {
                            "type": "command",
                            "id": uuid4().hex,
                            "action": action,
                            "args": payload,
                            "expires_at": int(time.time() * 1000) + 10_000,
                        },
                    )
                    reply = await read_frame(control.recv())
                    assert reply["ok"] is True
                    return reply["value"]

                with pytest.raises(Exception, match="invalid offset"):
                    await send_file(conn, audio_path)
                assert not any((exchange.state_dir / "incoming").iterdir())
                for path, body, context in (
                    (audio_path, audio_body, False),
                    (context_path, context_body, True),
                ):
                    payload = args(path.name, body, context=context)
                    assert await command("material.prepare", payload) == {"upload_required": True}
                    if context:
                        # Finish an incomplete file stream, then observe the actual resume offset.
                        attachment_id = parse_submission(payload).attachment.id
                        header = {"type": "file", "id": attachment_id, **payload["attachment"]}
                        partial = await conn.open_bi()
                        await write_frame(partial.send(), header)
                        assert await read_frame(partial.recv()) == {
                            "type": "file_offset",
                            "offset": 0,
                        }
                        await partial.send().write_all(body[:7])
                        await partial.send().finish()
                        assert (await read_frame(partial.recv()))["ok"] is False
                        resumed = await conn.open_bi()
                        await write_frame(resumed.send(), header)
                        assert await read_frame(resumed.recv()) == {
                            "type": "file_offset",
                            "offset": 7,
                        }
                        await resumed.send().write_all(body[7:])
                        await resumed.send().finish()
                        assert await read_frame(resumed.recv()) == {
                            "type": "file_result",
                            "ok": True,
                        }
                    else:
                        await send_file(conn, path)
                    receipt = await command("material.submit", payload)
                    assert receipt["state"] == ("dispatched" if context else "accepted")
                    assert await command("material.prepare", payload) == {
                        "upload_required": False,
                        "receipt": {**receipt, "duplicate": True},
                    }
                with closing(sqlite3.connect(inbox.root / "materials.sqlite3")) as db:
                    assert dict(db.execute("SELECT kind,payload FROM materials_v1")) == {
                        "recording_audio": audio_body,
                        "recording_context": context_body,
                    }
                assert not any((exchange.state_dir / "incoming").iterdir())
                assert await exchange.revoke("alice", redeemed["device_id"])
        finally:
            if phone is not None:
                await phone.close()
            await exchange.close()

    asyncio.run(run())


def test_account_disable_and_changed_staged_bytes(tmp_path, monkeypatch):
    from ear_device_exchange import sdk

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    active = True

    @contextmanager
    def admit(account):
        if account != "alice" or not active:
            raise ExchangeError("forbidden")
        yield

    exchange, _ = make_exchange(tmp_path, admit_account=admit)
    good_bytes = b"original bytes"
    audio = args("audio.m4a", good_bytes)
    invalid_context_bytes = gzip.compress(b"[]\n")
    invalid_context = args("bad.jsonl.gz", invalid_context_bytes, context=True)

    async def run():
        nonlocal active
        await exchange.start()
        try:
            with pytest.raises(ExchangeError, match="forbidden"):
                await token_for(exchange, "bob")
            invitation = await token_for(exchange)
            await exchange.redeem(invitation, _PEER, "Phone")
            active = False
            assert not await exchange.approve(SimpleNamespace(endpoint_id=_PEER))
            active = True
            await enroll(exchange, fake)
            assert await exchange.prepare(_PEER, audio) == {"upload_required": True}
            path = stage(exchange, audio, b"X" * len(good_bytes))
            assert await exchange.submit(_PEER, audio) == {"error": "invalid_request"}
            assert not path.exists()
            assert await exchange.prepare(_PEER, invalid_context) == {"upload_required": True}
            stage(exchange, invalid_context, invalid_context_bytes)
            assert await exchange.submit(_PEER, invalid_context) == {"error": "invalid_request"}
            active = False
            assert await exchange.prepare(_PEER, audio) == {"error": "forbidden"}
        finally:
            await exchange.close()

    asyncio.run(run())


def test_no_consumer_archives_only_authorized_audio(tmp_path, monkeypatch):
    from ear_device_exchange import sdk
    from ear_materials.originals import OriginalRequest

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    exchange, inbox = make_exchange(
        tmp_path, audio_route=lambda _: "originals", admit_account=lambda _: nullcontext()
    )
    body = b"synthetic archive"
    payload = args("audio.m4a", body)

    async def run():
        await exchange.start()
        try:
            source = "phone:" + await enroll(exchange, fake)
            assert await exchange.prepare(_PEER, args("audio.m4a", b"a" * 4097)) == {
                "error": "forbidden"
            }
            assert await exchange.prepare(_PEER, payload) == {"upload_required": True}
            stage(exchange, payload, body)
            receipt = await exchange.submit(_PEER, payload)
            assert receipt["state"] == "dispatched"
            assert inbox.deliver_once("audio", lambda *_: pytest.fail()) == "idle"
            assert (
                inbox.originals(OriginalRequest(op="list"), sources={source})["items"][0]["id"]
                == receipt["id"]
            )
            assert await exchange.prepare(_PEER, payload) == {
                "upload_required": False,
                "receipt": receipt | {"duplicate": True},
            }
        finally:
            await exchange.close()

    asyncio.run(run())


def test_desktop_invitation_pins_type_across_restart_revoke_and_repair(tmp_path, monkeypatch):
    from ear_device_exchange import sdk
    from ear_materials.originals import OriginalRequest

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    exchange, _ = make_exchange(
        tmp_path,
        audio_route=lambda _: "originals",
        admit_account=lambda _: nullcontext(),
        material_root=lambda _: tmp_path / "materials",
    )
    body = b"synthetic desktop recording"
    payload = args("desktop.m4a", body)

    async def run():
        await exchange.start()
        try:
            with pytest.raises(ExchangeError, match="invalid_request"):
                await exchange.create_invitation("alice", device_type="unknown")
            desktop = await token_for(exchange, device_type="desktop")
            phone = await token_for(exchange)
            device_id = (await exchange.redeem(desktop, _PEER, "Phone"))["device_id"]
            assert re.fullmatch(r"desktop_[0-9a-f]{32}", device_id)
            assert await exchange.approve(SimpleNamespace(endpoint_id=_PEER))
            fake.trust.add(_PEER)
            source = "desktop:" + device_id
            with pytest.raises(ExchangeError, match="forbidden"):
                await exchange.redeem(phone, _PEER, "New name")
            for key, spoof in (
                ("source", "phone:other"),
                ("device_type", "phone"),
                ("device_id", "forged"),
            ):
                for invalid in (
                    payload | {key: spoof},
                    payload | {"material": payload["material"] | {key: spoof}},
                ):
                    assert await exchange.prepare(_PEER, invalid) == {"error": "invalid_request"}
            assert await exchange.prepare(_PEER, payload) == {"upload_required": True}
            stage(exchange, payload, body)
            receipt = await exchange.submit(_PEER, payload)
            assert receipt["state"] == "dispatched"
            await exchange.close()
            await exchange.start()
            assert (await exchange.list_devices("alice"))[0]["device_type"] == "desktop"
            assert not await exchange.revoke("bob", device_id)
            assert await exchange.revoke("alice", device_id)
            assert await exchange.prepare(_PEER, payload) == {"error": "forbidden"}
            assert exchange._running().material_sources("alice") == {source}
            assert (await exchange.list_materials("alice", None))["items"][0]["id"] == receipt["id"]
            detail = OriginalRequest(op="detail", id=receipt["id"])
            assert (await exchange.originals("alice", detail))["source"] == source
            with pytest.raises(ExchangeError, match="not_found"):
                await exchange.originals("bob", detail)
            with pytest.raises(ExchangeError, match="forbidden"):
                await exchange.redeem(await token_for(exchange), _PEER, "Phone")
            again = await exchange.redeem(
                await token_for(exchange, device_type="desktop"), _PEER, "Renamed"
            )
            assert again["device_id"] == device_id
            assert await exchange.approve(SimpleNamespace(endpoint_id=_PEER))
            fake.trust.add(_PEER)
            assert await exchange.prepare(_PEER, payload) == {
                "upload_required": False,
                "receipt": receipt | {"duplicate": True},
            }
        finally:
            await exchange.close()

    asyncio.run(run())


@pytest.mark.parametrize("target", ["speech", "audio_both", "audio_speech", "audio_ambient"])
def test_route_selected_at_final_admission_and_never_on_replay(tmp_path, monkeypatch, target):
    from ear_device_exchange import sdk

    fake = FakeSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    admitted = False
    calls = []
    selected = "originals"

    @contextmanager
    def admit(subject):
        nonlocal admitted
        assert subject == "alice"
        admitted = True
        try:
            yield
        finally:
            admitted = False

    def lookup(subject):
        assert admitted and subject == "alice"
        calls.append(selected)
        if selected == "broken":
            raise RuntimeError("private details")
        return selected

    exchange, inbox = make_exchange(tmp_path, audio_route=lookup, admit_account=admit)
    body = b"synthetic recording"
    payload = args("audio.m4a", body)

    async def run():
        nonlocal selected
        await exchange.start()
        try:
            await enroll(exchange, fake)
            assert await exchange.prepare(_PEER, payload) == {"upload_required": True}
            stage(exchange, payload, body)
            assert calls == []
            for invalid in ("broken", "foreign_target"):
                selected = invalid
                assert await exchange.submit(_PEER, payload) == {"error": "unavailable"}
                assert inbox.high_watermark() == 0
            selected = target
            result = await exchange.submit(_PEER, payload)
            assert result["state"] == "accepted"
            selected = "originals"
            assert await exchange.submit(_PEER, payload) == result | {"duplicate": True}
            assert calls == ["broken", "foreign_target", target]
            assert inbox.deliver_once("audio", lambda *_: pytest.fail()) == "idle"
            assert inbox.deliver_once(target, lambda *_: None) == "dispatched"
        finally:
            await exchange.close()

    asyncio.run(run())
