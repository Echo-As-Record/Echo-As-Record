"""Synthetic profiles only: no external relay, operator secret or deployment changes."""

import asyncio
import json
import os
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from ear_device_exchange import DeviceExchange, ExchangeError, sdk
from ear_device_exchange.admin import Relay, check_relay

from modules.core.device_exchange.tests.test_exchange import (
    _OTHER,
    _PEER,
    FakeSDK,
    args,
    enroll,
    make_exchange,
    token_for,
)


async def put(exchange, revision, **body):
    return await exchange.set_admin_settings({"revision": revision, **body})


def test_scoped_purge_preserves_shared_settings_and_rejects_unknown_schema(tmp_path):
    from ear_device_exchange.registry import Device, Registry

    reg = Registry(tmp_path)
    reg.activate(Device("a", _PEER, "alice", "First", 1))
    reg.activate(Device("b", _OTHER, "bob", "Second", 1))
    with reg.connect() as db, db:
        db.execute("UPDATE exchange_admin_v1 SET pairing=0,revision=1 WHERE id=1")
        db.execute("INSERT INTO exchange_secret_v1 VALUES ('operator','synthetic-only')")
        db.execute(
            "CREATE TRIGGER foreign_hook AFTER DELETE ON exchange_devices_v1 "
            "BEGIN DELETE FROM exchange_secret_v1; END"
        )
    with pytest.raises(ExchangeError, match="unavailable"):
        reg.purge_endpoints("alice", erase=(_PEER,))
    assert reg.endpoint(_PEER) is not None
    with reg.connect() as db, db:
        db.execute("DROP TRIGGER foreign_hook")
    assert reg.purge_endpoints("alice", erase=(_PEER,)) == (_PEER,)
    assert reg.purge_endpoints("alice") == () and reg.purge_endpoints("bob") == (_OTHER,)
    with reg.connect() as db:
        assert db.execute("SELECT pairing,revision FROM exchange_admin_v1").fetchall() == [(0, 1)]
        assert db.execute("SELECT token FROM exchange_secret_v1").fetchall() == [
            ("synthetic-only",)
        ]


def test_private_settings_restart_and_pairing_gate(tmp_path, monkeypatch):
    fake = FakeSDK()
    original = "https://original.invalid:8443"
    replacement = "https://replacement.invalid"
    sdk_configs = []

    def make_sdk(exchange, profile):
        sdk_configs.append((exchange.relay_url, exchange.relay_quic_port, exchange.relay_token))
        return fake

    monkeypatch.setattr(sdk, "build_sdk", make_sdk)
    exchange, _ = make_exchange(tmp_path, relay_url=original, relay_token="synthetic-origin")

    async def run():
        await exchange.start()
        try:
            old = await enroll(exchange, fake)
            issued = await token_for(exchange)
            await exchange.redeem(await token_for(exchange), _OTHER, "Pending")
            initial = await exchange.get_admin_settings()
            assert initial["revision"] == 0 and not initial["restart_required"]
            assert initial["relay"] == {
                "url": original,
                "quic_port": None,
                "token_configured": True,
            }
            relay = {
                "url": replacement,
                "quic_port": 8444,
                "token_action": "replace",
                "token": "synthetic-new",
            }
            state = await put(exchange, 0, allow_new_pairing=False, relay=relay)
            assert state["revision"] == 1 and state["restart_required"]
            assert state["effective_relay"] == initial["relay"]
            assert "synthetic" not in json.dumps(state)
            assert sdk_configs == [(original, None, "synthetic-origin")]
            with pytest.raises(ExchangeError, match="forbidden"):
                await token_for(exchange)
            with pytest.raises(ExchangeError, match="invalid_invitation"):
                await exchange.redeem(issued, _OTHER, "Late")
            # Switching it back on must not revive issued invitations or pending SDK grants.
            state = await put(exchange, 1, allow_new_pairing=True)
            assert not await exchange.approve(SimpleNamespace(endpoint_id=_OTHER))
            with pytest.raises(ExchangeError, match="invalid_invitation"):
                await exchange.redeem(issued, _OTHER, "Late")
            await put(exchange, 2, allow_new_pairing=False)
            assert (await exchange.list_devices("alice"))[0]["device_id"] == old
            assert await exchange.prepare(_PEER, args("a.m4a", b"a")) == {"upload_required": True}
            with pytest.raises(ExchangeError, match="conflict"):
                await put(exchange, 1, allow_new_pairing=True)
            assert (exchange.state_dir / "devices.sqlite3").stat().st_mode & 0o777 == 0o600
            await exchange.close()
            # Fresh instance, original host config still supplied; override wins after restart.
            fresh = DeviceExchange(
                exchange.state_dir,
                origin=exchange.origin,
                resolve_route=exchange.resolve_route,
                relay_url=original,
                relay_token="synthetic-host-rotated",
            )
            await fresh.start()
            try:
                assert sdk_configs[-1] == (replacement, 8444, "synthetic-new")
                saved = await fresh.get_admin_settings()
                assert saved["revision"] == 3 and not saved["allow_new_pairing"]
                assert not saved["restart_required"] and saved["relay"] == saved["effective_relay"]
                cleared = await put(
                    fresh, 3, relay={"url": None, "quic_port": None, "token_action": "clear"}
                )
                assert cleared["restart_required"] and not cleared["relay"]["token_configured"]
                await fresh.close()
                await fresh.start()
                assert sdk_configs[-1] == (None, None, None)
            finally:
                await fresh.close()
        finally:
            await exchange.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "body",
    [
        {"allow_new_pairing": False},
        {"revision": 0},
        {"revision": True, "allow_new_pairing": True},
        {"revision": 0, "origin": "https://bogus.invalid"},
        {"revision": 0, "allow_new_pairing": 1},
        *(
            {"revision": 0, "relay": {"url": url, "quic_port": None, "token_action": "clear"}}
            for url in (
                "",
                "http://new.invalid",
                "https://host.invalid?q=x",
                "https://x@host.invalid",
                "https://host.invalid/path",
                "https://host.invalid#fragment",
                "https://host.invalid:0",
                "https://host.invalid\\@evil.invalid",
                "https://[::1%25iface]",
                "https://host.invalid\n",
            )
        ),
        *(
            {"revision": 0, "relay": fields}
            for fields in (
                {"url": None, "quic_port": 42, "token_action": "clear"},
                {"url": None, "quic_port": None, "token_action": "keep"},
                {"url": "https://new.invalid", "quic_port": None, "token_action": "keep"},
                {"url": "https://original.invalid", "quic_port": 5000, "token_action": "keep"},
                {"url": "https://original.invalid", "quic_port": True, "token_action": "clear"},
                {
                    "url": "https://original.invalid",
                    "quic_port": None,
                    "token_action": "replace",
                    "token": "bad\n",
                },
                {
                    "url": "https://original.invalid",
                    "quic_port": None,
                    "token_action": "clear",
                    "token": "x",
                },
            )
        ),
    ],
)
def test_bad_changes_preserve_previous_settings(tmp_path, monkeypatch, body):
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: FakeSDK())
    exchange, _ = make_exchange(
        tmp_path, relay_url="https://original.invalid", relay_token="synthetic-key"
    )

    async def run():
        await exchange.start()
        try:
            before = await exchange.get_admin_settings()
            with pytest.raises(ExchangeError, match=r"^invalid_request$"):
                await exchange.set_admin_settings(body)
            assert await exchange.get_admin_settings() == before
        finally:
            await exchange.close()

    asyncio.run(run())


def test_deployment_reference_no_copy_or_cross_destination_reuse(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr(sdk, "build_sdk", lambda *_: FakeSDK())
    exchange, _ = make_exchange(
        tmp_path, relay_url="https://first.invalid", relay_token="host-test"
    )
    db_path = exchange.state_dir / "devices.sqlite3"

    async def run():
        await exchange.start()
        try:
            state = await put(
                exchange,
                0,
                relay={"url": "https://first.invalid", "quic_port": None, "token_action": "keep"},
            )
            assert not state["restart_required"] and state["relay"]["token_configured"]
            with closing(sqlite3.connect(db_path)) as db:
                assert db.execute("SELECT token_ref FROM exchange_admin_v1").fetchall() == [
                    ("deployment",)
                ]
                assert not db.execute("SELECT * FROM exchange_secret_v1").fetchall()
        finally:
            await exchange.close()
        fresh = DeviceExchange(
            exchange.state_dir,
            origin=exchange.origin,
            resolve_route=exchange.resolve_route,
            relay_url="https://next.invalid",
            relay_token="unrelated-destination",
        )
        await fresh.start()
        try:
            assert fresh.relay_url == "https://first.invalid" and fresh.relay_token is None
            for n in range(1, 3):
                await put(
                    fresh,
                    n,
                    relay={
                        "url": "https://first.invalid",
                        "quic_port": None,
                        "token_action": "replace",
                        "token": f"replacement-{n}",
                    },
                )
            with closing(sqlite3.connect(db_path)) as db:
                assert db.execute("SELECT * FROM exchange_secret_v1").fetchall() == [
                    ("operator", "replacement-2")
                ]
                assert "replacement-" not in repr(
                    db.execute("SELECT * FROM exchange_admin_v1").fetchall()
                )
            await put(fresh, 3, relay={"url": None, "quic_port": None, "token_action": "clear"})
            with closing(sqlite3.connect(db_path)) as db:
                assert not db.execute("SELECT * FROM exchange_secret_v1").fetchall()
        finally:
            await fresh.close()
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("DELETE FROM exchange_admin_v1")
        with pytest.raises(ExchangeError, match="unavailable"):
            await fresh.start()

    asyncio.run(run())


def test_private_store_rejects_wrong_permissions_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: FakeSDK())
    exchange, _ = make_exchange(tmp_path)

    async def run():
        await exchange.start()
        db = exchange.state_dir / "devices.sqlite3"
        try:
            db.chmod(0o644)
            with pytest.raises(ExchangeError, match="unavailable"):
                await put(exchange, 0, allow_new_pairing=False)
            assert (await exchange.get_admin_settings())["allow_new_pairing"]
        finally:
            db.chmod(0o600)
            await exchange.close()
        fresh, _ = make_exchange_in_another_root(tmp_path)
        fresh.state_dir.mkdir(mode=0o700)
        os.symlink(db, fresh.state_dir / "devices.sqlite3")
        with pytest.raises(ExchangeError, match="unavailable"):
            await fresh.start()

    asyncio.run(run())


def make_exchange_in_another_root(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    return make_exchange(other)


def test_active_relay_probe_only_no_token_or_application_request(tmp_path, monkeypatch):
    class LiveSDK(FakeSDK):
        endpoint_id = _PEER
        _listener = SimpleNamespace(done=lambda: False)

    fake = LiveSDK()
    monkeypatch.setattr(sdk, "build_sdk", lambda *_: fake)
    exchange, _ = make_exchange(
        tmp_path, relay_url="https://active.invalid:8443", relay_token="private-synthetic"
    )
    writer = MagicMock()
    connect = AsyncMock(return_value=(object(), writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)

    async def run():
        await exchange.start()
        try:
            await put(
                exchange,
                0,
                relay={
                    "url": "https://pending.invalid",
                    "quic_port": 9001,
                    "token_action": "clear",
                },
            )
            checked = await exchange.check_admin_settings()
            assert checked == {
                "service": "running",
                "origin": exchange.origin,
                "relay": "tls_ok",
                "admission": "unknown",
                "end_to_end": "not_tested",
            }
            call = connect.await_args
            assert call is not None and call.args == ("active.invalid", 8443)
            assert set(call.kwargs) == {"ssl"}
            assert call.kwargs["ssl"].check_hostname
            assert call.kwargs["ssl"].verify_mode == ssl.CERT_REQUIRED
            writer.write.assert_not_called()
            connect.side_effect = ssl.SSLError()
            assert (await exchange.check_admin_settings())["relay"] == "unreachable"
            fake._listener = SimpleNamespace(done=lambda: True)
            with pytest.raises(ExchangeError, match="unavailable"):
                await exchange.check_admin_settings()
        finally:
            await exchange.close()
        with pytest.raises(ExchangeError, match="unavailable"):
            await exchange.check_admin_settings()
        connect.side_effect = None
        assert await check_relay(Relay("http://legacy.invalid", None, None)) == "tcp_ok"
        connect.assert_awaited_with("legacy.invalid", 80, ssl=None)

    asyncio.run(run())
