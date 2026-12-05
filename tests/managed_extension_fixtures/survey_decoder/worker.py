"""Separately installed test worker. No filesystem path to the account's inbox."""

import json
import os
import signal
import socket
import sys
from pathlib import Path

from ear_contracts import new_id
from ear_module_sdk import ModuleContext
from ear_module_sdk.managed_materials import ManagedMaterialConsumer
from ear_storage_client import Context, Create
from managed_module_tick import permitted, serve
from pydantic import SecretStr

MODULE = "survey_decoder"


def main():
    config = json.loads(sys.stdin.readline())
    # Inner uid 0 is the host's *ordinary* scheduler uid. Never execute as it.
    assert os.geteuid() > 0 and not os.getgroups()
    status = Path("/proc/self/status").read_text()
    assert "NoNewPrivs:\t1" in status and "CapEff:\t0000000000000000" in status
    origin, token = config["origin"], config["worker_token"]
    with (
        ModuleContext.connect(
            MODULE, storage_url=config["storage_url"], storage_token=config["storage_token"]
        ) as ctx,
        ManagedMaterialConsumer(origin, token, MODULE) as consumer,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):

        def handle(delivery, stream, settings):
            assert delivery.target == MODULE and delivery.source == "survey_capture"
            assert delivery.material.kind == "survey_fix"
            point = json.load(stream)
            assert set(point) == {"x", "y"}
            # Only an actual consumer can derive this number. Result refers to the
            # server's receipt, not an ID or expected output sent by the driver.
            payload = {
                "score": point["x"] * settings["user"]["values"]["scale"] + point["y"],
                "receipt": delivery.id,
            }
            ctx.storage.write(
                [Create(MODULE + "_result", new_id(), payload)], Context.system()
            ).check()

        path = Path(config["socket"])
        path.parent.mkdir(mode=0o750)
        path.parent.chmod(0o750)
        stopping = False

        def stop(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        listener.bind(str(path))
        pin = path.lstat()
        try:
            path.chmod(0o660)
            listener.listen(4)
            print("ready", flush=True)
            serve(
                listener,
                subject=config["subject"],
                module_id=MODULE,
                scheduler_uid=0,
                permit=lambda: permitted(origin, SecretStr(token), config["subject"], MODULE),
                tick=lambda ticket: consumer.run_configured_once(handle, ticket=ticket),
                stopping=lambda: stopping,
            )
        finally:
            current = path.lstat()
            if (current.st_dev, current.st_ino) == (pin.st_dev, pin.st_ino):
                path.unlink()


if __name__ == "__main__":
    main()
