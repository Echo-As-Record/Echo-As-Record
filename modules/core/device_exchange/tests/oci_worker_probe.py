"""Opt-in, disposable, Linux OCI loopback acceptance. No bind mounts, image pulls or host TCP.

Pass a local worker image ID and optionally a distinct upgrade image ID (both sha256:…).
The same source is piped into disposable setup/phone containers. No test code is installed
in the worker; both worker generations run the image's *default* command as its default UID.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

ROOT = Path("/exchange")
PARTS = ("state", "materials", "rpc", "directory", "config", "phone")
PY = "/app/.venv/bin/python"
UID = 10001


def put(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump(value, f)


def initialize():
    from ear_api.account_directory import AccountDirectory

    assert os.getuid() == UID
    os.umask(0o077)
    cfg = ROOT / "config"
    directory = ROOT / "directory/accounts.json"
    accounts = AccountDirectory(directory)
    owner = accounts.bootstrap(subject="alice").credential
    accounts.request_initialization(owner)
    assert accounts.finish_initialization("alice", ready=True)
    bob = accounts.create(owner, subject="bob").credential
    accounts.request_initialization(bob)
    assert accounts.finish_initialization("bob", ready=True)
    auth = secrets.token_urlsafe(32)
    x = cfg / "exchange.json"
    put(
        x,
        {
            "state_dir": str(ROOT / "state"),
            "materials_root": str(ROOT / "materials"),
            "audio_target": "speech",
            "bind": "127.0.0.1:38791",
        },
    )
    put(
        cfg / "worker.json",
        {
            "exchange_config": str(x),
            "directory_file": str(directory),
            "socket_path": str(ROOT / "rpc/w.sock"),
            "bearer": auth,
            "origin": "https://example.invalid",
        },
    )
    put(ROOT / "phone/fixture.json", {"secret": secrets.token_hex(32), "auth": auth})


async def phone(phase):
    import iroh  # pyright: ignore[reportMissingImports]
    from ear_api.device_socket import SocketExchange, SocketExchangeError
    from earlink.transfer import send_file  # pyright: ignore[reportMissingImports]
    from earlink.wire import DATA_ALPN, PAIR_ALPN, read_frame, write_frame  # pyright: ignore[reportMissingImports]

    home = ROOT / "phone"
    state = json.loads((home / "fixture.json").read_bytes())
    assert os.getuid() == UID and os.getgid() == UID
    api = SocketExchange(ROOT / "rpc/w.sock", bearer=state["auth"])
    await api.start()
    client = await iroh.Endpoint.bind(
        iroh.EndpointOptions(
            preset=iroh.preset_minimal(),
            relay_mode=iroh.RelayMode.disabled(),
            bind_addr="127.0.0.1:0",
            secret_key=bytes.fromhex(state["secret"]),
        )
    )
    try:
        async with asyncio.timeout(15):
            while True:
                try:
                    if (await api.check_admin_settings())["service"] == "running":
                        break
                except SocketExchangeError:
                    pass
                await asyncio.sleep(0.05)
        if phase == "pair":
            invitation = await api.create_invitation("alice")
            token = parse_qs(urlsplit(invitation["link"]).query)["token"][0]
            device = await api.redeem(token, str(client.id()), "Synthetic OCI phone")
            b64 = device["invite"].removeprefix("earlink-pair:")
            desc = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
            assert desc["relay"] == "" and "127.0.0.1:38791" in desc["addrs"]
            record = {"server_id": desc["id"], "device_id": device["device_id"], "receipts": []}
        else:
            record = json.loads((home / "paired.json").read_bytes())
            desc = None
        addr = iroh.EndpointAddr(
            iroh.EndpointId.from_string(record["server_id"]), None, ["127.0.0.1:38791"]
        )
        if desc is not None:
            pair = await client.connect(addr, PAIR_ALPN)
            channel = await pair.open_bi()
            await write_frame(
                channel.send(),
                {"type": "pair", "invite": desc["invite"], "name": "Synthetic OCI phone"},
            )
            assert (await read_frame(channel.recv()))["type"] == "paired"
            pair.close(0, b"paired")
        assert [d["device_id"] for d in await api.list_devices("alice")] == [record["device_id"]]
        assert await api.list_devices("bob") == [] and not await api.revoke(
            "bob", record["device_id"]
        )
        conn = await client.connect(addr, DATA_ALPN)
        ctrl = await conn.open_bi()
        await write_frame(ctrl.send(), {"type": "hello"})
        assert (await read_frame(ctrl.recv()))["type"] == "hello"

        async def cmd(action, args):
            await write_frame(
                ctrl.send(),
                {
                    "type": "command",
                    "id": uuid4().hex,
                    "action": action,
                    "args": args,
                    "expires_at": int(time.time() * 1000) + 10000,
                },
            )
            reply = await read_frame(ctrl.recv())
            assert reply["ok"] is True
            return reply["value"]

        for i, (kind, body, name, media) in enumerate(
            (
                ("recording_audio", b"synthetic OCI fixture", "fixture.m4a", "audio/mp4"),
                (
                    "recording_context",
                    gzip.compress(b'{"type":"baseline"}\n', mtime=0),
                    "fixture.jsonl.gz",
                    "application/gzip",
                ),
            )
        ):
            payload = {
                "material": {
                    "kind": kind,
                    "version": 1,
                    "material_id": kind,
                    "media_type": media,
                    "captured_at": "2026-01-01T00:00:00Z",
                    "capture_id": "oci-1",
                },
                "attachment": {
                    "name": name,
                    "size": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                },
            }
            prep = await cmd("material.prepare", payload)
            if phase == "pair":
                assert prep == {"upload_required": True}
                path = home / name
                path.write_bytes(body)
                await send_file(conn, path)
                result = await cmd("material.submit", payload)
                assert result["duplicate"] is False and result["state"] == (
                    "accepted" if i == 0 else "dispatched"
                )
                record["receipts"].append(result)
            else:
                expected = record["receipts"][i] | {"duplicate": True}
                assert (
                    prep == {"upload_required": False, "receipt": expected}
                    and await cmd("material.submit", payload) == expected
                )
        conn.close(0, b"done")
        if phase == "pair":
            assert record["receipts"][0]["id"] != record["receipts"][1]["id"]
            put(home / "paired.json", record)
    finally:
        await client.close()
        await api.close()


def live_verify(image, upgrade=None):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("pass an immutable local image id")
    source = Path(__file__).read_bytes()
    label = "ear.worker.oci=" + uuid4().hex

    # Local rootful socket only. Never use ambient Docker remote context, registries or ports.
    def docker(*args, blob=None):
        return (
            subprocess.check_output(
                [
                    "docker",
                    "--config",
                    "/proc/self/fd",
                    "--host",
                    "unix:///var/run/docker.sock",
                    *args,
                ],
                input=blob,
                timeout=55,
            )
            .decode()
            .strip()
        )

    if upgrade is not None and (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", upgrade) or upgrade == image
    ):
        raise ValueError("upgrade needs a distinct immutable local image")
    for expected in {image, upgrade or image}:
        spec = json.loads(docker("image", "inspect", expected))[0]
        c = spec["Config"]
        assert (
            spec["Id"] == expected
            and c["User"] == "10001:10001"
            and c["Entrypoint"] == [PY, "-I", "-B", "-m", "ear_device_exchange.worker"]
            and c["Cmd"] == ["/exchange/config/worker.json"]
            and not c.get("Volumes")
        )
    base = [
        "--pull=never",
        "--label",
        label,
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=160",
        "--memory=384m",
    ]
    volumes = {}

    def mounts(parts, ro=()):
        result = []
        for name in parts:
            result += [
                "--mount",
                f"type=volume,source={volumes[name]},target=/exchange/{name},volume-nocopy"
                + (",readonly" if name in ro else ""),
            ]
        return result

    def helper(action, *, parts=PARTS, ro=(), network="none", root=False):
        argv = [
            "run",
            "--rm",
            "-i",
            *base,
            "--network",
            network,
            *mounts(parts, ro),
            "--entrypoint",
            PY,
        ]
        if root:
            argv += ["--user=0:0", "--cap-add=CHOWN"]
        docker(*argv, image, "-IB", "-", action, blob=source)

    def ids(kind):
        return (
            docker("ps", "-a", "-q", "--no-trunc", "--filter", "label=" + label).splitlines()
            if kind == "container"
            else docker("volume", "ls", "-q", "--filter", "label=" + label).splitlines()
        )

    try:
        # Entirely distinct source/credentials/stores for each synthetic installation.
        for case in ("a", "b"):
            volumes = {n: "ear-dx-" + label.split("=")[1] + "-" + case + "-" + n for n in PARTS}
            for v in volumes.values():
                assert v not in docker("volume", "ls", "-q", "--filter", "name=" + v).splitlines()
                assert docker("volume", "create", "--label", label, v) == v
            # New named volumes are root-owned. Only this offline initializer gets CHOWN;
            # it sees no bind mounts or Docker socket. All other processes use image UID.
            helper("prepare-volumes", root=True)
            helper("initialize")
            generations = []
            for phase in ("pair", "reconnect"):
                parts = PARTS[:-1]
                ro = ("config", "directory")
                selected = (upgrade or image) if phase == "reconnect" else image
                cid = docker("run", "-d", *base, "--network=none", *mounts(parts, ro), selected)
                assert re.fullmatch("[0-9a-f]{64}", cid)
                generations.append(cid)
                meta = json.loads(docker("inspect", cid))[0]
                hc = meta["HostConfig"]
                assert (
                    meta["Image"] == selected
                    and meta["Config"]["User"] == "10001:10001"
                    and hc["NetworkMode"] == "none"
                    and hc["ReadonlyRootfs"]
                    and not hc["Privileged"]
                    and hc["CapDrop"] == ["ALL"]
                    and not hc["CapAdd"]
                    and not hc["PortBindings"]
                    and hc["SecurityOpt"] == ["no-new-privileges:true"]
                )
                assert sorted(
                    (m["Type"], m["Name"], m["Destination"], m["RW"]) for m in meta["Mounts"]
                ) == sorted(("volume", volumes[n], "/exchange/" + n, n not in ro) for n in parts)
                # A separate fixture container joins *only* the worker's isolated loopback
                # namespace. It never receives the account, state or materials volumes.
                helper(phase, parts=("rpc", "phone"), ro=("rpc",), network="container:" + cid)
                docker("stop", "--time", "12", cid)
                meta = json.loads(docker("inspect", cid))[0]
                assert meta["State"]["ExitCode"] == 0 and not meta["State"]["OOMKilled"]
                docker("rm", cid)
            assert generations[0] != generations[1]
            helper("receipts", parts=("materials",), ro=("materials",))
            print(
                "case",
                case,
                ": two isolated workers, paired receipts and idempotent reconnect: OK",
                flush=True,
            )
    finally:
        for cid in ids("container"):
            assert (
                re.fullmatch(r"[a-f0-9]{64}", cid)
                and json.loads(docker("inspect", cid))[0]["Config"]["Labels"].get("ear.worker.oci")
                == label.split("=")[1]
            )
            docker("rm", "-f", cid)
        for v in ids("volume"):
            assert (
                re.fullmatch("ear-dx-" + label.split("=")[1] + "-[ab]-[a-z]+", v)
                and json.loads(docker("volume", "inspect", v))[0]["Labels"].get("ear.worker.oci")
                == label.split("=")[1]
            )
            docker("volume", "rm", v)
        assert not ids("container") and not ids("volume")
        print("no fixture containers or volumes remain", flush=True)


async def timed(phase):
    async with asyncio.timeout(35):
        await phone(phase)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("acceptance requires assertions")
    if len(sys.argv) not in (2, 3) or (
        len(sys.argv) == 3 and not sys.argv[1].startswith("sha256:")
    ):
        raise SystemExit("provide local image ID and optional distinct upgrade image ID")
    mode = sys.argv[1]
    if mode in {"prepare-volumes", "initialize", "pair", "reconnect", "receipts"} and (
        __file__ != "<stdin>" or not Path("/.dockerenv").is_file()
    ):
        raise SystemExit("fixture-only action; invoke the host driver with an image IID")
    if mode == "prepare-volumes":
        for n in PARTS:
            p = ROOT / n
            assert p.resolve() == p and not list(p.iterdir())
            p.chmod(0o700)
            os.chown(p, UID, UID)
    elif mode == "initialize":
        initialize()
    elif mode in ("pair", "reconnect"):
        asyncio.run(timed(mode))
    elif mode == "receipts":
        p = ROOT / "materials" / hashlib.sha256(b"alice").hexdigest()
        assert list((ROOT / "materials").iterdir()) == [p]
        with sqlite3.connect(f"file:{p}/materials.sqlite3?mode=ro&immutable=1", uri=True) as db:
            assert db.execute("SELECT count(*) FROM materials_v1").fetchone() == (2,)
    else:
        live_verify(mode, sys.argv[2] if len(sys.argv) == 3 else None)
