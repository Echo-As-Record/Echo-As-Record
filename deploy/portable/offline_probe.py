"""CI only. Run with the bundled Python in a clean no-network Linux test container."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


def main():
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        sys.exit("this probe needs a private, loopback-only network namespace")
    if os.access("/bundle", os.W_OK) or Path("/usr/bin/python3").exists():
        sys.exit("expected read-only release and no system Python")
    home = Path("/tmp/test-home")
    home.mkdir(mode=0o700)  # refuse to adopt any previous installation
    env = {"HOME": str(home), "PATH": ""}
    root = "http://127.0.0.1:18186"
    process = subprocess.Popen(["/bundle/ear"], env=env)
    try:
        until = time.monotonic() + 30
        while process.poll() is None and time.monotonic() < until:
            try:
                with urlopen(root + "/results/", timeout=2) as reply:
                    if reply.status == 200:
                        break
            except (URLError, TimeoutError):
                time.sleep(0.1)
        else:
            sys.exit("offline first start failed")
        owner = json.loads((home / ".local/state/ear-portable/handoff/owner.json").read_bytes())
        req = Request(root + "/v1/me", headers={"Authorization": "Bearer " + owner["credential"]})
        with urlopen(req, timeout=3) as reply:
            if json.load(reply) != {"subject": "owner", "role": "admin"}:
                sys.exit("offline owner authentication failed")
        subprocess.run(["/bundle/ear", "stop"], env=env, check=True, timeout=55)
        if process.wait(timeout=5):
            sys.exit("offline service did not exit successfully")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
    print("PASS: offline first start and owner authentication with no host Python")


if __name__ == "__main__":
    main()
