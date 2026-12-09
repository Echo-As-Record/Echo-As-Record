"""CI only. Run with the bundled Python in a clean no-network Linux test container."""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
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
    subprocess.run(["/bundle/ear", "start"], env=env, check=True, timeout=90, capture_output=True)
    try:
        with urlopen(root + "/results/", timeout=3) as reply:
            if reply.status != 200:
                sys.exit("offline first start failed")
        owner = json.loads((home / ".local/state/ear-portable/handoff/owner.json").read_bytes())
        req = Request(root + "/v1/me", headers={"Authorization": "Bearer " + owner["credential"]})
        with urlopen(req, timeout=3) as reply:
            if json.load(reply) != {"subject": "owner", "role": "admin"}:
                sys.exit("offline owner authentication failed")
    finally:
        subprocess.run(["/bundle/ear", "stop"], env=env, check=True, timeout=95)
    print("PASS: offline first start and owner authentication with no host Python")


if __name__ == "__main__":
    main()
