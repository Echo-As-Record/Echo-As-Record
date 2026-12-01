"""Read lane settings from a private volume, not Docker environment or argv."""

import json
import os
import re
import stat
import sys
from pathlib import Path


def private_json(name):
    path = Path("/run/preview-storage-flow") / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > 4096
        ):
            raise ValueError("unsafe private runtime file")
        return json.load(stream)


def main():
    (mode,) = sys.argv[1:]
    lane = os.environ["PREVIEW_ACCOUNT"]
    if lane not in ("a", "b"):
        raise ValueError("invalid lane")
    if mode == "provision":
        # The volume is scoped to this release/UID. An existing receipt, even
        # empty, is never truncated. The provisioner also checks the actual FD.
        os.umask(0o077)
        fd = os.open("/out/flow.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.dup2(fd, 1)
        if fd != 1:
            os.close(fd)
        os.execv(sys.executable, [sys.executable, "-B", "/flow_provision.py", mode])
    if any(key.startswith(("EAR_NATS_", "EAR_RECORDING_PUBLISH_")) for key in os.environ):
        raise ValueError("unexpected runtime environment")
    if mode in ("serve", "rollback"):
        policy = private_json("policy.json")
        if (
            set(policy) != {"EAR_RECORDING_PUBLISH_PRINCIPAL_ID", "EAR_RECORDING_PUBLISH_PROFILE"}
            or policy["EAR_RECORDING_PUBLISH_PROFILE"] != "preview-synthetic"
            or not re.fullmatch(r"[0-9a-f-]{36}", policy["EAR_RECORDING_PUBLISH_PRINCIPAL_ID"])
        ):
            raise ValueError("invalid publisher policy")
        os.environ.update(policy)
    if mode in ("serve", "relay"):
        broker = private_json("broker.json")
        if set(broker) != {"token"} or not re.fullmatch(r"[A-Za-z0-9_-]{43}", broker["token"]):
            raise ValueError("invalid broker token")
        os.environ.update(
            EAR_NATS_SERVERS=f"nats://flow-nats-{lane}:4222",
            EAR_NATS_TOKEN=broker["token"],
            EAR_NATS_STREAM=f"EAR_PREVIEW_FLOW_{lane.upper()}",
            EAR_NATS_PREFIX=f"ear.preview.flow.{lane}",
        )
        os.execv(sys.executable, [sys.executable, "-B", "/flow_provision.py", mode])
    if mode == "rollback":
        os.execv(sys.executable, [sys.executable, "-B", "/preview.py", "serve"])
    raise ValueError("unknown runtime mode")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("preview flow runtime configuration refused")
