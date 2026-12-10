"""Offline acceptance for a NEW disposable release (not for a running personal site).

Start a release with external origin https://ear.example.test, a fixed free
127.0.0.1 UDP bind and no relay. In a separate environment with the locked
worker SDK, Node and Chromium, run from the repo root:

    python -B deploy/portable/accept_devices.py --port PORT --chrome CHROMIUM \
        --create-disposable-account < PRIVATE_OWNER_HANDOFF

This creates an account and retains synthetic materials. Restart is via the
administrator's module UI. To also restart the entire native instance, pass
--restart-ear /absolute/path/to/ear with the same HOME, XDG and site config as
at startup. The default ephemeral UDP bind may change on restart; use the
explicit --ephemeral-bind smoke check for that case, without restart coverage.
The browser emulates the HTTPS proxy hop via CDP, not TLS or WAN.

--verify-recording is NEVER for production or an existing instance. It requires
--restart-ear with an absolute unpacked native executable, an initially EMPTY
0700 temporary HOME under /tmp or /var/tmp, and no XDG overrides or stdin handoff.
It starts and stops its own disposable release and retains private test data.
Run with the locked SDK, pytest, httpx and a short HOME path for Unix sockets.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import hashlib
import http.client
import ipaddress
import json
import os
import re
import runpy
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import wave
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

SITE = "https://ear.example.test"
PHONE = "Synthetic phone"


def require(ok, message):
    if not ok:
        raise ValueError(message)


@contextmanager
def devices(chrome, port, tmp):
    driver = subprocess.Popen(
        [
            "node",
            str(Path(__file__).with_suffix(".js")),
            str(chrome),
            str(tmp / "profile"),
            str(port),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        env={"HOME": str(tmp), "PATH": os.environ["PATH"], "TMPDIR": str(tmp)},
    )
    try:
        yield driver
    finally:
        assert driver.stdin and driver.stdout
        driver.stdin.close()
        try:
            driver.wait(timeout=10)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(driver.pid, signal.SIGKILL)
            driver.wait()
        driver.stdout.close()
    require(driver.returncode == 0, "unclean browser exit")


def redeem(port, link, endpoint, target):
    # Phone-only operation. Never send an account token, resolve the invitation
    # host, follow redirects, consult ambient proxies or accept a relay address.
    parsed = urlsplit(link)
    query = parse_qs(parsed.query, strict_parsing=True)
    require(
        parsed.scheme == "ear-device-pair"
        and not (parsed.netloc or parsed.path or parsed.fragment)
        and query["origin"] == [SITE]
        and len(query["token"]) == 1,
        "wrong invitation",
    )
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        conn.request(
            "POST",
            "/v1/devices/redeem",
            json.dumps({"token": query["token"][0], "endpoint_id": endpoint, "name": PHONE}),
            {"Host": urlsplit(SITE).netloc, "Origin": SITE, "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        require(response.status == 200, "redeem failed")
        encoded = json.loads(response.read(65536))["invite"]
    finally:
        conn.close()
    require(encoded.startswith("earlink-pair:"), "wrong SDK envelope")
    body = encoded.removeprefix("earlink-pair:")
    descriptor = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    require(descriptor["relay"] == "", "relay not allowed")
    direct = [
        addr
        for addr in descriptor["addrs"]
        if re.fullmatch(re.escape(target) + r":[1-9][0-9]{0,4}", addr)
        and int(addr.split(":")[1]) <= 65535
    ]
    require(len(direct) == 1, "need one matching isolated address")
    return descriptor["id"], descriptor["invite"], direct


def materials(root, *, recording=False):
    audio = root / ("synthetic.wav" if recording else "silence.wav")
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes((202).to_bytes(2, "little") * 32000 if recording else bytes(32000))
    context = root / "synthetic.jsonl.gz"
    context.write_bytes(gzip.compress(b'{"type":"baseline","context":{}}\n', mtime=0))
    for path, kind, mime in (
        (audio, "recording_audio", "audio/wav"),
        (context, "recording_context", "application/gzip"),
    ):
        yield (
            path,
            {
                "material": {
                    "kind": kind,
                    "version": 1,
                    "material_id": kind,
                    "captured_at": "2026-01-01T00:00:00Z",
                    "ended_at": "2026-01-01T00:00:02Z" if recording else "2026-01-01T00:00:01Z",
                    "media_type": mime,
                    "capture_id": "portable-synthetic",
                },
                "attachment": {
                    "name": path.name,
                    "size": path.stat().st_size,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                },
            },
        )


def native(ear, port, *, restart=False, env=None):
    """Only control the local CLI instance that matches the operator's test port."""
    require(ear.is_absolute(), "absolute executable required")
    status = subprocess.check_output(
        [ear, "status", "--json"],
        env=env,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
    )
    info = json.loads(status)
    require(info["status"] == "running" and info["port"] == port, "wrong instance")
    if restart:
        subprocess.run(
            [ear, "restart"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=120,
        )


async def exercise(phone, ui, tmp, port, restart_ear, ephemeral_bind, target, recording=None):
    import iroh
    from earlink.transfer import send_file
    from earlink.wire import DATA_ALPN, PAIR_ALPN, read_frame, write_frame

    await ui("enable")
    invitation = await ui("invite")
    server_id, secret, direct = redeem(port, invitation["link"], str(phone.id()), target)
    addr = iroh.EndpointAddr(iroh.EndpointId.from_string(server_id), None, direct)
    async with asyncio.timeout(15):
        pair = await phone.connect(addr, PAIR_ALPN)
        handshake = await pair.open_bi()
        await write_frame(handshake.send(), {"type": "pair", "invite": secret, "name": PHONE})
        require((await read_frame(handshake.recv()))["type"] == "paired", "pair rejected")
        pair.close(0, b"paired")
    await ui("listed")
    print("PASS: WebUI enabled module, issued invitation and listed SDK handset", flush=True)

    async def connect():
        connection = await phone.connect(addr, DATA_ALPN)
        stream = await connection.open_bi()
        await write_frame(stream.send(), {"type": "hello"})
        require((await read_frame(stream.recv()))["type"] == "hello", "hello missing")

        async def command(action, args):
            request = {
                "type": "command",
                "id": uuid4().hex,
                "expires_at": int(time.time() * 1000) + 10000,
                "action": action,
                "args": args,
            }
            await write_frame(stream.send(), request)
            reply = await read_frame(stream.recv())
            require(reply["ok"] is True, "command failed")
            return reply["value"]

        return connection, command

    async def replay(command, receipts):
        for args, receipt in receipts:
            duplicate = receipt | {"duplicate": True}
            expected = {"upload_required": False, "receipt": duplicate}
            require(await command("material.prepare", args) == expected, "prepare mismatch")
            require(await command("material.submit", args) == duplicate, "duplicate mismatch")

    receipts = []
    async with asyncio.timeout(30):
        conn, command = await connect()
        for path, args in materials(tmp, recording=recording is not None):
            prepared = await command("material.prepare", args)
            require(prepared == {"upload_required": True}, "unexpected replay")
            await send_file(conn, path)
            receipt = await command("material.submit", args)
            expected = "dispatched" if path.suffix == ".gz" else "accepted"
            require(receipt["duplicate"] is False and receipt["state"] == expected, "bad receipt")
            require(isinstance(receipt["id"], str) and receipt["id"], "missing id")
            receipts.append((args, receipt))
        require(len({r["id"] for _, r in receipts}) == 2, "receipt collision")
    if recording is not None:
        print("PASS: fresh SDK receipts accepted; waiting for Storage publication", flush=True)
        await asyncio.to_thread(recording.verify, receipts[0][1]["id"])
        # The original id is stable; only its delivery state has advanced.
        receipts[0][1]["state"] = "dispatched"
    async with asyncio.timeout(30):
        await replay(command, receipts)
    print("PASS: synthetic WAV + Context durable receipts and replay", flush=True)

    async def disconnected(connection):
        async with asyncio.timeout(5):
            while connection.close_reason() is None:
                await asyncio.sleep(0.05)

    layers = [] if ephemeral_bind else ["module"]
    if restart_ear:
        layers.append("native")
    if ephemeral_bind:
        print("SKIP: restart checks explicitly disabled for ephemeral UDP port", flush=True)
    for layer in layers:
        if layer == "module":
            await ui("restart")
        else:
            await asyncio.to_thread(
                native, restart_ear, port, restart=True, env=recording.env if recording else None
            )
            await ui("running")
        await disconnected(conn)
        await ui("listed")
        async with asyncio.timeout(20):
            # Same phone, original server id and address. No fresh invite or pairing.
            conn, command = await connect()
            await replay(command, receipts)
        print(f"PASS: {layer} restart, original pairing and both receipts survived", flush=True)
    await ui("revoke")
    await disconnected(conn)
    await ui(
        "materials",
        receipts=[r["id"] for _, r in reversed(receipts)],
        dispatched=recording is not None,
    )
    if recording is not None:
        await asyncio.to_thread(recording.verify, receipts[0][1]["id"])
    print("PASS: raw materials app showed original receipts after device revocation", flush=True)
    await ui("disable")
    print("PASS: WebUI revoked active device, empty refreshed list and module stopped")


def addresses(bridge):
    if bridge is None:
        return "127.0.0.1", "127.0.0.1"
    # Only the disposable Compose test supplies these values, from Docker inspect.
    subnet, local, target = bridge
    network = ipaddress.IPv4Network(subnet)
    require(
        any(
            network.subnet_of(ipaddress.IPv4Network(n))
            for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ),
        "private bridge required",
    )
    require(
        local != target and all(ipaddress.IPv4Address(addr) in network for addr in (local, target)),
        "wrong bridge endpoints",
    )
    return local, target


async def run(args, recording=None):
    import iroh

    local, target = addresses(args.isolated_bridge)
    account = runpy.run_path(str(Path(__file__).with_name("accept_browser.py")))
    step = account["step"]
    owner = recording.owner if recording else json.loads(sys.stdin.buffer.read(4097))
    require(owner["subject"] == "owner", "fresh owner required")
    admin = owner["credential"]
    if args.restart_ear:
        native(args.restart_ear, args.port, env=recording.env if recording else None)
    subject = "accept-" + secrets.token_hex(6)
    chrome = args.chrome.resolve(strict=True)
    # The existing loopback-only WebUI driver checks for exactly owner before writing.
    with account["browser"](chrome, args.port) as browser:
        token = step(browser, "create", subject=subject, peers=["owner"], token=admin)["credential"]
        step(browser, "uninitialized", subject=subject, token=token)
        step(browser, "initialize_any")
        step(browser, "ready", subject=subject)
        if recording is not None:
            recording.before(step, browser, subject, token)
    print("PASS: WebUI created and initialized disposable ordinary user", flush=True)
    if recording is not None:
        recording.activate()
    with (
        tempfile.TemporaryDirectory(prefix="ear-devices-") as root,
        devices(chrome, args.port, Path(root)) as driver,
    ):

        async def ui(action, **kwargs):
            credential = admin if action in {"enable", "restart", "disable", "running"} else token
            return await asyncio.to_thread(step, driver, action, token=credential, **kwargs)

        loop = asyncio.get_running_loop()
        if not isinstance(loop, asyncio.BaseEventLoop):
            raise RuntimeError("SDK acceptance requires an asyncio base event loop")
        iroh.iroh_ffi.uniffi_set_event_loop(loop)
        phone = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_minimal(),
                relay_mode=iroh.RelayMode.disabled(),
                bind_addr=local + ":0",
            )
        )
        try:
            await exercise(
                phone,
                ui,
                Path(root),
                args.port,
                args.restart_ear,
                args.ephemeral_bind,
                target,
                recording,
            )
        finally:
            await phone.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    restart = parser.add_mutually_exclusive_group()
    restart.add_argument("--restart-ear", type=Path, help="also restart this disposable native EAR")
    restart.add_argument("--ephemeral-bind", action="store_true", help="skip restart checks for :0")
    parser.add_argument("--create-disposable-account", required=True, action="store_true")
    parser.add_argument(
        "--isolated-bridge",
        nargs=3,
        metavar=("CIDR", "GATEWAY", "WORKER"),
        help="only for a disposable internal Compose network",
    )
    parser.add_argument(
        "--verify-recording",
        action="store_true",
        help="NEVER production: verify synthetic recording on a new temporary native instance",
    )
    options = parser.parse_args()
    if not 1 <= options.port <= 65535:
        parser.error("invalid local port")
    try:
        if options.verify_recording:
            scenario = runpy.run_path(str(Path(__file__).with_name("accept_device_recording.py")))
            with scenario["disposable"](options) as recording:
                asyncio.run(run(options, recording))
        else:
            asyncio.run(run(options))
    except Exception as exc:
        # SDK and browser exceptions may carry invitation material. No raw traceback.
        sys.exit(f"FAIL: device acceptance ({type(exc).__name__}); check last completed stage")
