"""Opt-in cross-image live purge smoke: immutable local API + worker, no host data or TCP.

Runs the real fresh initializer and worker entrypoint on one disposable named volume.
The fixture publishes its own test admission; it does not exercise rootless host enrollment,
Postgres, host journals or systemd. The worker tests cover real Iroh payloads separately.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import uuid
from contextlib import ExitStack
from pathlib import Path

PY = "/app/.venv/bin/python"
REPO = Path(__file__).resolve().parents[2]
PROFILE = "account-purge-earlink-v1"
API_ENV = [
    "EAR_API_DEVICE_SOCKET_CONFIG=/ear-c32/api-config/device-socket.json",
    "EAR_API_DEVICE_MODULE_DIR=/ear-c32/api-run/device-module",
    "EAR_API_ACCOUNT_PURGE=1",
    "EAR_API_LIFECYCLE_PROFILE=" + PROFILE,
]
PREPARE = """from pathlib import Path
from ear_api.account_directory import AccountDirectory
from ear_api.device_never import CONFIG,DIRECTORY,ACTIVE,GENESIS
import os
# This is a synthetic admission fixture, not a deployment admission command.
os.umask(0o077)
p=CONFIG/ACTIVE
with p.open('xb') as f:
 os.fchmod(f.fileno(),0o400); f.write((CONFIG/GENESIS).read_bytes())
a=AccountDirectory(DIRECTORY/'accounts.json')
owner=a.bootstrap(subject='owner').credential
Path('/fixture/owner').write_text(owner.get_secret_value())
for name in ('alice','bob'):
 token=a.create(owner,subject=name).credential
 a.request_initialization(token); assert a.finish_initialization(name,ready=True)
"""
SELECT = """from pathlib import Path
from pydantic import SecretStr
from ear_api.account_directory import AccountDirectory
from ear_api.device_never import DIRECTORY
owner=SecretStr(Path('/fixture/owner').read_text())
d=AccountDirectory(DIRECTORY/'accounts.json')
a=d.read_account(owner,subject='alice')
r=d.request_purge(owner,subject='alice',confirm_subject='alice',expected_revision=a.revision)
print(r.revision)
"""
EXERCISE = """import asyncio,os,sys,time
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from ear_api import device_never as d
from ear_api.device_config import configured_socket_exchange
from ear_api.device_purge import request_from_api
from ear_api.device_socket import SocketExchangeError
assert d.enabled()
async def invites():
 c=configured_socket_exchange(str(d.CONFIG/d.CLIENT)); await c.start()
 try:
  async with asyncio.timeout(25):
   while True:
    try: await c.require_ready(); break
    except SocketExchangeError: await asyncio.sleep(.1)
  for user in ('alice','bob'):
   row=await c.create_invitation(user)
   (Path('/fixture')/user).write_text(parse_qs(urlsplit(row['link']).query)['token'][0])
 finally: await c.close()
async def survivor():
 c=configured_socket_exchange(str(d.CONFIG/d.CLIENT)); await c.start()
 try:
  try: await c.redeem(Path('/fixture/alice').read_text(),'a'*64,'synthetic')
  except SocketExchangeError as exc: assert exc.code in ('invalid_invitation','forbidden')
  else: raise AssertionError('retired invite accepted')
  assert (await c.redeem(Path('/fixture/bob').read_text(),'b'*64,'synthetic'))['device_id']
 finally: await c.close()
os.umask(0o077)
if sys.argv[1]=='prepare': asyncio.run(invites())
else:
 args=('alice','alice',int(sys.argv[2]))
 if sys.argv[1]=='purge':
  proof=request_from_api(*args,'capture')['proof']
  assert request_from_api(*args,'absent',proof)=={'absent':False}
  assert request_from_api(*args,'remove',proof)=={'removed':True}
  assert request_from_api(*args,'absent',proof)=={'absent':True}
  assert request_from_api(*args,'remove',proof)=={'removed':True}
  asyncio.run(survivor())
 else:
  try: request_from_api(*args,'capture')
  except SocketExchangeError as exc: assert exc.code=='unavailable'
  else: raise AssertionError('offline worker attested device absence')
"""


def verify(api: str, worker: str, *, migrated: bool = False) -> None:
    nonce = uuid.uuid4().hex
    label, volume = "ear.test.purge=" + nonce, "ear-purge-fixture-" + nonce
    name = volume + "-worker"

    def docker(*args, data=None):
        return subprocess.check_output(
            ["docker", "--config", "/proc/self/fd", "--host", "unix:///var/run/docker.sock", *args],
            input=data,
            text=True,
            timeout=65,
        ).strip()

    for image in (api, worker):
        if (
            not re.fullmatch(r"sha256:[0-9a-f]{64}", image)
            or docker("image", "inspect", image, "--format", "{{.Id}}") != image
        ):
            raise ValueError("expected a local immutable image ID")
    base = [
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=180",
        "--label",
        label,
    ]

    def mounts(mapping):
        args = []
        for dst, (src, ro) in mapping.items():
            spec = f"type=volume,source={volume},target={dst},volume-nocopy"
            args.extend(
                [
                    "--mount",
                    spec + (",volume-subpath=" + src if src else "") + (",readonly" if ro else ""),
                ]
            )
        return args

    dirs = {
        "/ear-c32/" + p: ("mapped/" + p, True) for p in ("directory", "api-config", "device-rpc")
    }
    fixture = {"/fixture": ("mapped/bootstrap", False)}
    work = {
        "/exchange/" + dst: (src, ro)
        for dst, src, ro in (
            ("state", "device-exchange/state", False),
            ("materials", "device-exchange/materials", False),
            ("rpc", "mapped/device-rpc", False),
            ("directory", "mapped/directory", True),
            ("config", "device-exchange/config", True),
        )
    }

    def helper(mapping, program, *args, root=False, data=None):
        flags = (
            ["--user=0:0", "--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE"]
            if root
            else ["--user=10001:10001"]
        )
        env = [part for v in API_ENV for part in ("--env", v)]
        return docker(
            "run",
            "--rm",
            "-i",
            *base,
            *flags,
            *env,
            *mounts(mapping),
            "--entrypoint",
            PY,
            api,
            "-IB",
            "-c",
            program,
            *args,
            data=data,
        )

    with ExitStack() as stack:

        def clean_volume():
            assert (
                docker(
                    "volume", "inspect", volume, "--format", '{{index .Labels "ear.test.purge"}}'
                )
                == nonce
            )
            docker("volume", "rm", volume)

        assert not docker("volume", "ls", "-q", "--filter", "name=^" + volume + "$")
        assert docker("volume", "create", "--label", label, volume) == volume
        stack.callback(clean_volume)
        setup = (REPO / "deploy/fresh-host/container_setup.py").read_text()
        site = json.dumps({"server": {"external_https_origin": "https://example.invalid"}})
        helper(
            {"/new": ("", False)},
            setup,
            "account-purge-v1" if migrated else PROFILE,
            root=True,
            data=site,
        )
        rw = {k: (v[0], False) for k, v in dirs.items() if k != "/ear-c32/device-rpc"}
        helper(fixture | rw, PREPARE)
        if migrated:
            # Only the marker and fixture's device provisioning are exercised here,
            # not host replacement, systemd admission or pg cleanup. The ready
            # users and owner predate the conversion and must continue to work.
            generation = uuid.uuid4().hex + uuid.uuid4().hex
            helper(
                rw,
                """import sys,json
from ear_api import device_never as d
old=json.loads((d.CONFIG/d.GENESIS).read_bytes())['generation']
d.migrate(d.CONFIG,d.DIRECTORY,old_generation=old,new_generation=sys.argv[1])
assert not (d.CONFIG/d.ACTIVE).exists()
""",
                generation,
            )
            helper(
                {"/new": ("", False)},
                "__name__ = 'fixture'\n"
                + setup
                + "\nos.umask(0o077); c=json.load(sys.stdin)\n"
                + "origin=c['server']['external_https_origin']\n"
                + "setup_device(Path('/new'), origin, sys.argv[1], c)",
                generation,
                root=True,
                data=site,
            )
            helper(
                rw,
                """import os
from ear_api import device_never as d
with (d.CONFIG/d.ACTIVE).open('xb') as f:
 os.fchmod(f.fileno(),0o400); f.write((d.CONFIG/d.GENESIS).read_bytes())
""",
            )
        cid = docker("run", "-d", *base, "--name", name, *mounts(work), worker)
        assert re.fullmatch("[0-9a-f]{64}", cid)

        def clean_worker():
            assert (
                docker("inspect", cid, "--format", '{{index .Config.Labels "ear.test.purge"}}')
                == nonce
            )
            docker("rm", "-f", cid)

        stack.callback(clean_worker)
        helper(fixture | dirs, EXERCISE, "prepare")
        rev = helper(fixture | {"/ear-c32/directory": ("mapped/directory", False)}, SELECT)
        assert rev.isdecimal()
        helper(fixture | dirs, EXERCISE, "purge", rev)
        docker("stop", "--time", "15", cid)
        assert docker("inspect", cid, "--format", "{{.State.ExitCode}}") == "0"
        helper(fixture | dirs, EXERCISE, "offline", rev)
    print(
        "Candidate images: scoped live capture/remove/absent, sibling invite, offline refusal: OK"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("api_image")
    parser.add_argument("worker_image")
    parser.add_argument(
        "--migrated-fixture",
        action="store_true",
        help="start with two ready users in the old device-free proof family",
    )
    args = parser.parse_args()
    verify(args.api_image, args.worker_image, migrated=args.migrated_fixture)
