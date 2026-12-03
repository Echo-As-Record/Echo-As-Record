"""Remote worker for the synthetic Daily Digest; no external effects."""

import os
import re
import stat
import time
from pathlib import Path

from ear_module_sdk import ModuleContext

TOKEN_FILE = Path("/run/secrets/interaction_worker_token")


def digest(_request_id, payload, settings):
    prefix = settings["values"]["prefix"]
    days = payload["days"]
    if type(prefix) is not str or len(prefix) > 50 or type(days) is not int or not 1 <= days <= 7:
        raise ValueError("invalid digest inputs")
    return {
        "prefix": prefix,
        "days": days,
        "digest": f"{prefix}: synthetic digest for {days} day(s)",
    }


def read_token():
    fd = os.open(TOKEN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o444
            or info.st_size != 43
        ):
            raise RuntimeError("invalid digest worker secret file")
        raw = stream.read(44)
    if re.fullmatch(rb"[A-Za-z0-9_-]{43}", raw) is None:
        raise RuntimeError("invalid digest worker secret")
    return raw.decode("ascii")


def main():
    with ModuleContext.connect(
        "daily_digest",
        interaction_worker_url="http://api:8086",
        interaction_worker_token=read_token(),
        interaction_worker_host="127.0.0.1:18286",
    ) as ctx:
        tasks = ctx.tasks
        if tasks is None:
            raise RuntimeError("missing digest worker binding")
        while True:
            if tasks.run_once(digest) is None:
                time.sleep(0.5)


if __name__ == "__main__":
    main()
