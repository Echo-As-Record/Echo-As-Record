"""Private call for the fixed, attested managed API's deployment namespace.

Never exposed as a public HTTP operation. Lack of config cannot establish that
historical device data does not exist; only the positively identified live
sidecar can attest it. Never discover another socket, print a token or retry.
"""

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

from ear_api.device_config import configured_socket_exchange
from ear_api.device_socket import SocketExchangeError

_API_DIRECTORY = Path("/ear-c32/directory")


def request_from_api(
    logical: str, physical: str, revision: int, action: str, proof: str | None = None
) -> dict:
    from ear_api import device_never

    profile = os.environ.get(device_never.ENV)
    if profile == device_never.MANAGED:
        # This generation always needs a live authenticated worker receipt, even
        # when stopped or never paired. No fallback to the device-free proof.
        if not device_never.enabled() or _API_DIRECTORY != device_never.DIRECTORY:
            raise SocketExchangeError("unavailable")
    elif "EAR_API_DEVICE_MODULE_DIR" in os.environ:
        raise SocketExchangeError("unavailable")
    elif profile is not None or device_never.marked(_API_DIRECTORY):
        return device_never.result(logical, physical, revision, action, proof)
    path = os.environ.get("EAR_API_DEVICE_SOCKET_CONFIG")
    if (
        not path
        or os.environ.get("EAR_API_DEVICE_EXCHANGE_CONFIG") is not None
        or action not in {"capture", "remove", "absent"}
    ):
        raise SocketExchangeError("unavailable")
    client = configured_socket_exchange(path)
    anchor = _API_DIRECTORY.stat()
    if (
        _API_DIRECTORY.resolve(strict=True) != _API_DIRECTORY
        or not stat.S_ISDIR(anchor.st_mode)
        or stat.S_IMODE(anchor.st_mode) != 0o700
        or anchor.st_uid != os.geteuid()
    ):
        raise SocketExchangeError("unavailable")
    args: dict[str, Any] = {
        "logical": logical,
        "physical": physical,
        "revision": revision,
        "directory_id": [anchor.st_dev, anchor.st_ino],
    }
    if proof is not None:
        args["proof"] = proof

    async def run():
        await client.start()
        try:
            return await client._request(action, args)
        finally:
            await client.close()

    return asyncio.run(run())
