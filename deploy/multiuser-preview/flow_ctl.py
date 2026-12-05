"""Release operator for exactly the authorized vm-octopus preview.

Read FLOW.md first. Outputs are step labels, never Compose or HTTP bodies.
"""

import argparse
import copy
import fcntl
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, overload

import ctl
import interactions
from interaction_probe import expect, status

P = "ear-preview-5c281890f2eaf711"
API = "sha256:007675f22162786ec78eb1b985b05ab8b799513cafb8d93e6d705902f986158d"
STORAGE = "sha256:80ffaa2792b32573e4088ba464d19f06e47a9138c913148648443bfc6b2a8409"
PG = "sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24"
NATS = "sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
HERE = Path(__file__).resolve().parent
LANES = "ab"
FIXTURE_START = "2026-11-05T09:00:00Z"
OLD = ("postgres", "storage-a", "storage-b", "api", "digest-a", "digest-b")
KINDS = ("owner", "storage", "receipt", "worker", "spool", "nats_config", "nats_data")
TYPES = ("flow-nats-", "flow-relay-", "flow-worker-")
ROOT = Path.home() / ".ear-octopus-parallel/fresh/multiuser-preview.Yj6o3TKi"
PRIOR = ROOT / "module-interaction-release.EpUo0Jlv/source/deploy/multiuser-preview"
BASE = ROOT / "source/deploy/multiuser-preview"
req = ctl.require

PROBE = """
import hashlib, json, sqlite3, sys
from pathlib import Path
result={}
for lane in 'ab':
    p=Path(f'/state/interactions-{lane}/daily_digest')
    assert (p/'interactions.sqlite3').is_file()
    db=sqlite3.connect((p/'interactions.sqlite3').as_uri()+'?mode=ro',uri=True,timeout=4)
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    assert db.execute('PRAGMA application_id').fetchone()[0]==0x45415249
    assert db.execute('PRAGMA user_version').fetchone()[0]==2
    pending=db.execute(
        "SELECT count(*) FROM jobs WHERE state IN ('queued','processing')"
    ).fetchone()[0]
    claims=db.execute('SELECT count(*) FROM remote_claims').fetchone()[0]
    settings=db.execute('SELECT * FROM settings').fetchall()
    jobs=db.execute(
        'SELECT seq, request_id, hex(payload_hash), state, payload, result FROM jobs ORDER BY seq'
    ).fetchall()
    digest=hashlib.sha256(json.dumps([settings,jobs],sort_keys=True).encode()).hexdigest()
    result[lane]={'pending':pending+claims,'digest':digest}
    db.close()
print(json.dumps(result))
"""

INIT = """
import json, os, stat, sys
from pathlib import Path
from ear_api.multiuser import MultiuserSettings
from ear_module_sdk import ModuleInteractions
os.umask(0o077)
s = MultiuserSettings.model_validate(json.load(sys.stdin))
paths=s.interaction_paths()
cat=s.model_copy(update={'interaction_workers': ()}).load_interaction_catalog()
assert paths
assert {name for name,item in cat.items() if item.external} == {'daily_digest','recording_demo'}
i=cat['recording_demo'].manifest.interaction
assert i and not i.settings and i.job_fields is not None
for account in s.accounts:
    subject=account.bindings[0].subject
    root=s.interaction_roots[subject]
    assert {p.name for p in root.iterdir()} <= {'daily_digest','recording_demo'}
    p=root/'recording_demo'
    p.mkdir(mode=0o700,exist_ok=True)
    a=p.lstat()
    assert stat.S_ISDIR(a.st_mode) and stat.S_IMODE(a.st_mode)==0o700 and a.st_uid==os.getuid()
    assert not any(p.iterdir())
    assert paths.module(subject,'recording_demo')==p
    ModuleInteractions(p).initialize({})
s.load_interaction_catalog(paths=paths)
"""

WRITE = """
import json, os, re, sys
from pathlib import Path
os.umask(0o077)
for name,value in json.load(sys.stdin).items():
    assert re.fullmatch(r'[a-zA-Z0-9_.]+',name) and name not in ('.','..')
    with (Path('/work')/name).open('x',encoding='utf-8') as f:
        f.write(value)
        f.flush()
        os.fsync(f.fileno())
"""


STREAM = """
import asyncio, json, os, sys
from pathlib import Path
from nats.aio.client import Client
from nats.js.errors import NotFoundError
from ear_storage.relay import RelayConfig, validate_stream
lane,=sys.argv[1:]
assert lane in ('a','b')
settings=json.loads(Path('/work/broker.json').read_text())
cfg=RelayConfig((f'nats://flow-nats-{lane}:4222',), token=settings['token'],
                **RelayConfig.capacity_from_env(os.environ),
                stream=f'EAR_PREVIEW_FLOW_{lane.upper()}', prefix=f'ear.preview.flow.{lane}')
async def quiet(_error):
    pass
async def ensure():
    nc=Client()
    try:
        await nc.connect(servers=list(cfg.servers),token=cfg.token,connect_timeout=2,
                         allow_reconnect=False,error_cb=quiet)
        js=nc.jetstream(timeout=2)
        try:
            stream=await js.stream_info(cfg.stream)
        except NotFoundError:
            stream=await js.add_stream(config=cfg.stream_config())
        validate_stream(stream.config,cfg)
    finally:
        await nc.close()
try:
    asyncio.run(asyncio.wait_for(ensure(),6))
except Exception as e:
    code=getattr(e,'err_code',None)
    print(type(e).__name__, code if type(code) is int else '-', file=sys.stderr)
    sys.exit(1)
"""


def log(message):
    print(datetime.now(UTC).isoformat(timespec="seconds"), message, flush=True)


class Release:
    def __init__(self):
        self.state = ROOT / "state"
        self.private = HERE.parent / "private"
        for path in (ROOT, self.state, HERE.parent, self.private):
            ctl.private_dir(path)
        req(
            HERE.name == "source"
            and HERE.parent.parent == ROOT
            and re.fullmatch(r"recording-flow-release\.[A-Za-z0-9]{8}", HERE.parent.name),
            "not an authorized private release path",
        )
        sock = Path("/run/user") / str(os.getuid()) / "docker.sock"
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("DOCKER_", "COMPOSE_", "PREVIEW_", "EAR_", "PG", "SSH_"))
        }
        self.env["DOCKER_HOST"] = "unix://" + str(sock)
        self.env["PATH"] = (
            str(Path.home() / ".local/state/ear-octopus-parallel/bin") + ":/usr/bin:/bin"
        )
        self.compose = str(Path.home() / ".ear-octopus-parallel/docker-compose")
        self.meta = ctl.load(self.state / "meta.json")
        self.prefix = P + "_flow_" + HERE.parent.name.rsplit(".", 1)[1].lower()
        daemon = json.loads(self.d("info", "--format", "{{json .}}"))
        req(
            self.meta["project"] == P
            and self.meta["storage"] == STORAGE
            and self.meta["pg"] == PG
            and daemon["ID"] == self.meta["daemon"] == "d46f9267-a656-45bc-b44b-1ded5e542a1c"
            and sock.is_socket()
            and sock.stat().st_uid == os.getuid()
            and "name=rootless" in daemon["SecurityOptions"]
            and daemon["OSType"] == "linux"
            and int(daemon["ServerVersion"].split(".")[0]) >= 28,
            "daemon or project pin mismatch",
        )
        self.pg = ctl.load(self.state / "pg.secret")
        upgrade = interactions.Upgrade(ctl, self.state, self.meta)
        req(upgrade.staged_image() == API, "old upgrade pin mismatch")
        self.old = upgrade.active
        self.old_hashes = {
            name: interactions.hashlib.sha256((self.state / name).read_bytes()).hexdigest()
            for name in ("api-config.json", "api-spec.json", "interactions-upgrade.json")
        }

    def run(self, cmd, *, data=None, env=None, label, timeout=125, raw=False):
        p = subprocess.run(
            cmd,
            input=data,
            capture_output=True,
            env=env or self.env,
            timeout=timeout,
            text=not raw,
            check=False,
        )
        req(p.returncode == 0, f"{label} failed (exit {p.returncode})")
        return p.stdout if raw else p.stdout.strip()

    def d(self, *args, **kwargs):
        kwargs.setdefault("label", "Docker " + args[0])
        return self.run(["docker", *args], **kwargs)

    def dc(self, mode, config, *args):
        root = PRIOR if mode == "prior" else BASE if mode == "stock" else HERE
        files = [root / "compose.yaml"]
        profiles = []
        if mode in ("prior", "flow"):
            files += [root / "compose.api.yaml", root / "compose.interactions.yaml"]
            profiles += ["api", "interactions"]
        if mode == "flow":
            files.append(HERE / "compose.flow.yaml")
            profiles.append("flow")
        if mode == "policy":
            files = [BASE / "compose.yaml", HERE / "compose.flow-rollback.yaml"]
        env = {
            **self.env,
            **self.pg,
            "PREVIEW_STORAGE_IMAGE": STORAGE,
            "PREVIEW_PG_IMAGE": PG,
            "PREVIEW_API_IMAGE": API,
            "PREVIEW_PORT": "18286",
            "PREVIEW_FLOW_NATS_IMAGE": NATS,
            "PREVIEW_FLOW_SOURCE": str(HERE),
            "PREVIEW_FLOW_PREFIX": self.prefix,
            "PREVIEW_API_CONFIG_JSON": json.dumps(config),
            "PREVIEW_PROBE_JSON": "{}",
        }
        for lane in LANES:
            up = lane.upper()
            env[f"PREVIEW_INTERACTIONS_{up}"] = f"{P}_interactions_{lane}"
            env[f"PREVIEW_INTERACTION_SECRET_{up}"] = str(
                self.state / "interactions-worker-secrets" / f"{lane}.token"
            )
        cmd = [self.compose, "--env-file", "/dev/null", "-p", P]
        for file in files:
            cmd += ["-f", str(file)]
        for profile in profiles:
            cmd += ["--profile", profile]
        return self.run(
            cmd + list(args),
            env=env,
            label="Compose "
            + mode
            + " "
            + args[0]
            + " "
            + next((a for a in args if a in OLD or a.startswith("flow-")), ""),
        )

    @overload
    def ctr(self, service: str, *, missing: Literal[False] = False) -> dict[str, Any]: ...

    @overload
    def ctr(self, service: str, *, missing: Literal[True]) -> dict[str, Any] | None: ...

    def ctr(self, service: str, *, missing: bool = False) -> dict[str, Any] | None:
        names = {*OLD, *(prefix + s for prefix in TYPES for s in LANES)}
        req(service in names, "service outside allowlist")
        ids = self.d(
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            "label=com.docker.compose.project=" + P,
            "--filter",
            "label=com.docker.compose.service=" + service,
            "--filter",
            "label=com.docker.compose.oneoff=False",
        ).splitlines()
        if not ids and missing:
            return None
        req(
            len(ids) == 1 and re.fullmatch(r"[a-f0-9]{64}", ids[0]),
            "unexpected container " + service,
        )
        return json.loads(self.d("inspect", ids[0]))[0]

    def formal(self):
        rows = self.d(
            "ps", "--no-trunc", "--format", '{{.ID}}|{{.Label "com.docker.compose.project"}}'
        ).splitlines()
        ids = [row.split("|")[0] for row in rows if row.split("|")[1] != P]
        req(ids and all(re.fullmatch("[a-f0-9]{64}", x) for x in ids), "outside fingerprint empty")
        lines = self.d(
            "inspect",
            "--format",
            "{{.Name}} {{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}}",
            *ids,
        )
        req("/ear-octopus-parallel-local-access-1 " in lines, "formal API access missing")
        return sorted(lines.splitlines())

    def volume(self, kind, lane):
        req(kind in KINDS and lane in LANES, "invalid volume type")
        return f"{self.prefix}_{kind}_{lane}"

    def sandbox(self, code, *, mounts=(), data=None, root=False, image=API):
        args = [
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--log-driver=none",
            "--memory=128m",
            "--pids-limit=32",
            "--cpus=0.5",
            "--user=" + ("0:0" if root else "10001:10001"),
            "--entrypoint=python",
        ]
        if root:
            args += ["--cap-add=CHOWN", "--cap-add=FOWNER", "--cap-add=DAC_OVERRIDE"]
        if data is not None:
            args.append("-i")
        for mount in mounts:
            args.extend(("--mount", mount))
        return self.d(*args, image, "-B", "-c", code, data=data, label="isolated helper")

    def m(self, name, dst, ro=False):
        return f"type=volume,src={name},dst={dst},volume-nocopy" + (",readonly" if ro else "")

    def queue_mounts(self, ro):
        return [
            self.m(f"{P}_interactions_{lane}", f"/state/interactions-{lane}", ro) for lane in LANES
        ]

    def put(self, kind, lane, **files):
        self.sandbox(
            WRITE, mounts=[self.m(self.volume(kind, lane), "/work")], data=json.dumps(files)
        )

    def stage(self):
        all_vol = set(self.d("volume", "ls", "-q").splitlines())
        req(not any(n.startswith(self.prefix + "_") for n in all_vol), "release volume collision")
        broker = {lane: secrets.token_urlsafe(32) for lane in LANES}
        for lane in LANES:
            for kind in KINDS:
                vol = self.volume(kind, lane)
                self.d("volume", "create", "--label", "ear.preview.flow=" + self.prefix, vol)
                self.sandbox(
                    "import os; p='/work'; assert not os.listdir(p); "
                    "os.chmod(p,0o700); os.chown(p,10001,10001)",
                    mounts=[self.m(vol, "/work")],
                    root=True,
                )
            owner = self.pg[f"PREVIEW_OWNER_{lane.upper()}_PASSWORD"]
            req(
                re.fullmatch("[0-9a-f]{64}", owner) is not None,
                "invalid private preview owner secret",
            )
            self.put("owner", lane, owner_password=owner)
            self.put("storage", lane, **{"broker.json": json.dumps({"token": broker[lane]})})
            conf = (
                "listen: 0.0.0.0:4222\n"
                f'authorization {{ token: "{broker[lane]}" }}\n'
                'jetstream { store_dir: "/data", max_mem_store: 32MB, max_file_store: 256MB }\n'
            )
            self.put("nats_config", lane, **{"nats.conf": conf})
            mount = self.m(self.volume("nats_config", lane), "/flow-nats", True)
            self.d(
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--log-driver=none",
                "--user=10001:10001",
                "--memory=128m",
                "--pids-limit=32",
                "--mount",
                mount,
                "--entrypoint=/usr/local/bin/nats-server",
                NATS,
                "-t",
                "-c",
                "/flow-nats/nats.conf",
                label="offline pinned broker configuration check " + lane,
            )
        for mode in ("flow", "prior", "policy", "stock"):
            self.dc(mode, self.old, "config", "--quiet")
        for lane in LANES:
            self.dc(
                "flow",
                self.old,
                "up",
                "-d",
                "--no-deps",
                "--wait",
                "--wait-timeout",
                "15",
                "flow-nats-" + lane,
            )
            self.broker_check(lane)
            self.broker_stream(lane)
            self.dc(
                "flow",
                self.old,
                "run",
                "--rm",
                "-T",
                "--no-deps",
                "--interactive=false",
                "--entrypoint",
                "python",
                "flow-provision-" + lane,
                "-B",
                "-c",
                "import os,sys; from pathlib import Path; "
                "sys.path.insert(0,'/'); from preview import dsn; "
                "dsn(os.environ['PREVIEW_ACCOUNT']); p=Path('/out'); "
                "assert p.stat().st_uid==os.geteuid() and not any(p.iterdir())",
            )
        log("both exact pinned NATS brokers staged and listening; Compose configurations validated")

    def broker_check(self, lane):
        ctr = self.ctr("flow-nats-" + lane)
        self.check_runtime(ctr, NATS, {f"flow_{lane}"})
        self.d("exec", ctr["Id"], "/usr/local/bin/nats-server", "-t", "-c", "/flow-nats/nats.conf")
        for _ in range(20):
            try:
                self.d(
                    "exec",
                    ctr["Id"],
                    "/bin/sh",
                    "-c",
                    "printf 'PING\\r\\n' | nc -w 1 127.0.0.1 4222 | grep -q '^INFO '",
                )
                return
            except ctl.Refused:
                time.sleep(0.25)
        req(False, "broker did not listen")

    def broker_stream(self, lane):
        net = f"{P}_flow_{lane}"
        obj = json.loads(self.d("network", "inspect", net))[0]
        req(
            obj["Internal"]
            and obj["Labels"]["com.docker.compose.project"] == P
            and set(obj["Containers"]) == {self.ctr("flow-nats-" + lane)["Id"]},
            "stream preparation requires a fresh own-lane network",
        )
        self.d(
            "run",
            "--rm",
            "--pull=never",
            "--network=" + net,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--log-driver=none",
            "--user=10001:10001",
            "--memory=128m",
            "--pids-limit=32",
            "--mount",
            self.m(self.volume("storage", lane), "/work", True),
            "--entrypoint=python",
            STORAGE,
            "-B",
            "-c",
            STREAM,
            lane,
            label="initialize exact isolated JetStream stream " + lane,
        )

    def check_runtime(self, ctr, image, nets, *, port=False):
        hc = ctr["HostConfig"]
        req(
            ctr["Image"] == image
            and ctr["State"]["Running"]
            and not hc["Privileged"]
            and not hc.get("Devices")
            and not hc.get("DeviceRequests")
            and set(ctr["NetworkSettings"]["Networks"]) == {f"{P}_{n}" for n in nets}
            and self.d("port", ctr["Id"]) == ("8086/tcp -> 127.0.0.1:18286" if port else ""),
            "runtime boundary mismatch " + ctr["Name"],
        )

    def check_api(self, config, root):
        c = self.ctr("api")
        self.check_runtime(
            c, API, {"account_a", "account_b", "edge", "worker_a", "worker_b"}, port=True
        )
        mounts = {m["Destination"]: m for m in c["Mounts"]}
        req(
            set(mounts)
            == {"/state/module-catalog", "/state/interactions-a", "/state/interactions-b"}
            and not mounts["/state/module-catalog"]["RW"]
            and mounts["/state/module-catalog"]["Source"] == str(root / "catalog")
            and all(
                mounts[f"/state/interactions-{lane}"]["Name"] == f"{P}_interactions_{lane}"
                for lane in LANES
            ),
            "unexpected API mounts",
        )
        code = (
            "import hashlib,json; from pathlib import Path; "
            "d=json.loads(Path('/run/secrets/api-config.json').read_bytes()); "
            "print(hashlib.sha256(json.dumps(d,sort_keys=True).encode()).hexdigest())"
        )
        req(
            self.d("exec", c["Id"], "python", "-B", "-c", code) == interactions.digest(config),
            "running API differs from retained private config",
        )

    def preflight(self):
        req(
            self.ctr("postgres")["Image"] == PG
            and self.d("port", self.ctr("postgres")["Id"]) == "",
            "preview PostgreSQL pin or port mismatch",
        )
        req(
            any(
                m.get("Name") == P + "_postgres_data"
                and m["Destination"] == "/var/lib/postgresql/data"
                for m in self.ctr("postgres")["Mounts"]
            ),
            "preview PostgreSQL volume mismatch",
        )
        self.check_api(self.old, PRIOR)
        code = (HERE / "flow_provision.py").read_text().split('if __name__ == "__main__":')[0]
        code += """
lane=os.environ['PREVIEW_ACCOUNT']
with psycopg.connect(target(lane)) as conn:
    conn.execute('SET TRANSACTION READ ONLY')
    profiles()
    preflight(conn,lane)
"""
        for lane in LANES:
            c = self.ctr("storage-" + lane)
            self.check_runtime(c, STORAGE, {f"db_{lane}", f"account_{lane}"})
            self.check_runtime(self.ctr("digest-" + lane), API, {f"worker_{lane}"})
            self.d(
                "exec",
                "-e",
                "PYTHONPATH=/",
                "-i",
                c["Id"],
                "python",
                "-B",
                "-",
                data=code,
                label="read-only flow preflight " + lane,
            )
        self.sandbox(
            "import shutil, ear_api.multiuser, ear_llm_gateway, ear_extraction, "
            "ear_storage_client; from ear_module_sdk import ModuleContext; "
            "assert shutil.which('ear-native-worker') and hasattr(ModuleContext,'tasks')"
        )
        self.baseline(self.old, with_flow=False)
        log("exact preview baseline and in-image requirements verified")

    def queue(self):
        return json.loads(self.sandbox(PROBE, mounts=self.queue_mounts(True)))

    def fence(self):
        # The finite worker may complete while the old listener is still live.
        deadline = time.monotonic() + 30
        while any(v["pending"] for v in self.queue().values()):
            req(time.monotonic() < deadline, "Daily Digest did not drain; no cutover attempted")
            time.sleep(1)
        api = self.ctr("api")
        self.d("stop", "-t", "45", api["Id"], timeout=52)
        with socket.socket() as sock:
            sock.settimeout(2)
            req(sock.connect_ex(("127.0.0.1", 18286)) != 0, "preview listener still reachable")
        final = self.queue()
        req(
            not any(v["pending"] for v in final.values()), "write raced the fence; refusing cutover"
        )
        req(self.ctr("api")["State"]["ExitCode"] == 0, "API did not stop gracefully")
        log("preview listener fenced; both Daily Digest queues have no pending jobs or leases")
        return final

    def backup(self):
        pg = self.ctr("postgres")["Id"]
        for lane in LANES:
            dump = self.d(
                "exec",
                "-u",
                "postgres",
                pg,
                "pg_dump",
                "--format=custom",
                "--dbname",
                "ear_preview_" + lane,
                raw=True,
                timeout=30,
                label="preview-only database backup",
            )
            req(dump.startswith(b"PGDMP"), "invalid PostgreSQL backup")
            with (self.private / f"baseline-{lane}.pgdump").open("xb") as f:
                f.write(dump)
                f.flush()
                os.fsync(f.fileno())
        log("both exact database baselines captured privately, original PG volume retained")

    def provision(self, lane):
        self.dc(
            "flow",
            self.old,
            "run",
            "--rm",
            "-T",
            "--no-deps",
            "--interactive=false",
            "flow-provision-" + lane,
        )
        # The actual provisioner writes to a newly created 0600 file. It is read
        # by another no-network helper into this process, never to a log/argv.
        raw = self.sandbox(
            "from pathlib import Path; import sys; "
            "sys.stdout.write(Path('/work/flow.json').read_text())",
            mounts=[self.m(self.volume("receipt", lane), "/work", True)],
        )
        bundle = json.loads(raw)
        ctl.save(self.private / f"provision-{lane}.json", bundle)
        req(
            bundle["lane"] == lane
            and bundle["api_binding"]["storage_url"] == f"http://storage-{lane}:8000",
            "provision receipt lane mismatch",
        )
        self.put("storage", lane, **{"policy.json": json.dumps(bundle["storage_env"])})
        ctl.save(self.private / f"policy-ready-{lane}.json", {"lane": lane})
        log("lane " + lane + " additive provisioning complete and fallback policy staged")
        return bundle

    def new_api(self, bundles):
        config = copy.deepcopy(self.old)
        for lane in LANES:
            b = bundles[lane]
            account = next(
                x for x in config["accounts"] if x["storage_url"] == f"http://storage-{lane}:8000"
            )
            account["storage_url"] = b["api_binding"]["storage_url"]
            binding = account["bindings"][0]
            binding["storage_token"] = b["api_binding"]["storage_token"]
            bearer = secrets.token_urlsafe(32)
            config["interaction_workers"].append(
                {"subject": binding["subject"], "module_id": "recording_demo", "token": bearer}
            )
            cfg = {
                "lane": lane,
                "spool": "/state/preview-flow",
                "fixture_start": FIXTURE_START,
                "clip_count": 8,
                "storage_url": "http://127.0.0.1:8000",
                **b["worker"],
            }
            self.put(
                "worker", lane, **{"lane.json": json.dumps(cfg), "interaction_worker_token": bearer}
            )
        ctl.save(self.private / "active-api.json", config)
        self.sandbox(
            INIT,
            mounts=[
                *self.queue_mounts(False),
                f"type=bind,src={HERE}/catalog,dst=/state/module-catalog,readonly",
            ],
            data=json.dumps(config),
        )
        return config

    def baseline(self, config, *, with_flow):
        for account in config["accounts"]:
            lane = account["storage_url"].split(":")[1][-1]
            t = account["bindings"][0]["token"]
            expect(
                status("GET", "/v1/me", t)["subject"] == account["bindings"][0]["subject"],
                "browser identity mismatch",
            )
            session = status("GET", "/v1/session", t)
            expect(
                session.get("user_modules") and not session.get("recording_upload"),
                "browser boundary changed",
            )
            modules = {x["module_id"] for x in status("GET", "/v1/user-modules", t)["items"]}
            expect(
                modules == ({"daily_digest", "recording_demo"} if with_flow else {"daily_digest"}),
                "catalog mismatch",
            )
            other = "b" if lane == "a" else "a"
            for name, suffix in (("activity", "1"), ("artifact", "2")):
                status(
                    "GET", f"/v1/records/{name}/019a0000-0000-7000-8000-0000000000{lane}{suffix}", t
                )
                status(
                    "GET",
                    f"/v1/records/{name}/019a0000-0000-7000-8000-0000000000{other}{suffix}",
                    t,
                    code=404,
                )
            if with_flow:
                demo = status("GET", "/v1/user-modules/recording_demo", t)
                expect(
                    demo["settings"] is None
                    and demo["settings_fields"] == {}
                    and set(demo["job_fields"]) == {"fixture"},
                    "task-only recording demo contract changed",
                )

    def verify_topology(self, config):
        self.check_api(config, HERE)
        api = self.ctr("api")
        for lane in LANES:
            self.broker_check(lane)
            s = self.ctr("storage-" + lane)
            r = self.ctr("flow-relay-" + lane)
            b = self.ctr("flow-nats-" + lane)
            w = self.ctr("flow-worker-" + lane)
            self.check_runtime(s, STORAGE, {f"db_{lane}", f"account_{lane}", f"flow_{lane}"})
            self.check_runtime(r, STORAGE, {f"db_{lane}", f"flow_{lane}"})
            self.check_runtime(self.ctr("digest-" + lane), API, {f"worker_{lane}"})
            h = w["HostConfig"]
            mounts = {m["Destination"]: m for m in w["Mounts"]}
            req(
                w["Image"] == API
                and w["State"]["Running"]
                and not w["RestartCount"]
                and h["NetworkMode"] == "container:" + s["Id"]
                and h["ReadonlyRootfs"]
                and h["CapDrop"] == ["ALL"]
                and not h["Privileged"]
                and not h.get("Devices")
                and not h.get("DeviceRequests")
                and self.d("port", w["Id"]) == ""
                and set(mounts)
                == {
                    "/demo/worker.py",
                    "/demo/flow_worker.py",
                    "/run/secrets",
                    "/run/preview-flow",
                    "/state",
                }
                and mounts["/state"]["Name"] == self.volume("spool", lane)
                and all(not mounts[x]["RW"] for x in mounts if x != "/state")
                and all(
                    mounts[x]["Name"] == self.volume("worker", lane)
                    for x in ("/run/secrets", "/run/preview-flow")
                ),
                "worker lane namespace, image or mounts mismatch",
            )
            for resource, members in (
                (f"flow_{lane}", {s["Id"], r["Id"], b["Id"]}),
                (f"account_{lane}", {s["Id"], api["Id"]}),
                (f"db_{lane}", {s["Id"], r["Id"], self.ctr("postgres")["Id"]}),
            ):
                net = json.loads(self.d("network", "inspect", P + "_" + resource))[0]
                req(
                    net["Internal"]
                    and not net["EnableIPv6"]
                    and net["Driver"] == "bridge"
                    and net["Labels"]["com.docker.compose.project"] == P
                    and set(net["Containers"]) == members
                    and (
                        not resource.startswith("flow_")
                        or net["Options"].get("com.docker.network.bridge.gateway_mode_ipv4")
                        == "isolated"
                    ),
                    "unexpected lane network participants",
                )
            code = (
                "import socket; socket.create_connection(('api',8086),3).close(); "
                "socket.create_connection(('127.0.0.1',8000),3).close()"
            )
            self.d(
                "exec",
                w["Id"],
                "python",
                "-B",
                "-c",
                code,
                label="worker DNS and lane loopback " + lane,
            )
        self.baseline(config, with_flow=True)
        log("topology, live credentials, baseline rows, catalog, and upload-disabled checks passed")

    def acceptance(self, config):
        by_lane = {
            a["storage_url"].split(":")[1][-1]: a["bindings"][0]["token"]
            for a in config["accounts"]
        }
        workbench = "/v1/user-modules/recording_demo/jobs"
        shared = str(uuid.uuid4())
        # Read the same opaque ID from the peer before it independently submits.
        status("POST", workbench, by_lane["a"], {"request_id": shared, "payload": {"fixture": 1}})
        status("GET", f"{workbench}/{shared}", by_lane["b"], code=404)
        status("POST", workbench, by_lane["b"], {"request_id": shared, "payload": {"fixture": 2}})
        receipts = {}
        deadline = time.monotonic() + 105
        for lane, clip in zip(LANES, ("clip-101", "clip-102"), strict=True):
            token = by_lane[lane]
            while True:
                job = status("GET", workbench + "/" + shared, token)
                if job["state"] == "succeeded":
                    break
                expect(
                    job["state"] in ("queued", "processing") and time.monotonic() < deadline,
                    "recording task blocked or timed out in lane " + lane,
                )
                time.sleep(0.5)
            result = job["result"]
            expect(
                result["status"] == "note_ready" and result["clip"] == clip,
                "recording result mismatch",
            )
            for key in ("feedback_id", "note_id"):
                expect(str(uuid.UUID(result[key])) == result[key], "invalid record ID")
            feedback = "/v1/feedback/" + result["feedback_id"] + "/status"
            note = "/v1/records/artifact/" + result["note_id"]
            expect(
                status("GET", feedback, token)["status"] == "succeeded", "feedback did not succeed"
            )
            expect(
                "Fabricated evidence only." in status("GET", note, token)["payload"]["body_md"],
                "persisted synthetic note missing",
            )
            peer = by_lane["b" if lane == "a" else "a"]
            status("GET", feedback, peer, code=404)
            status("GET", note, peer, code=404)
            receipts[lane] = {k: result[k] for k in ("clip", "date", "feedback_id", "note_id")}
            log(
                f"lane {lane}: {clip}, task and feedback succeeded, "
                "own note readable, peer note and feedback 404"
            )
        expect(
            all(receipts["a"][key] != receipts["b"][key] for key in ("feedback_id", "note_id")),
            "record identifiers crossed accounts",
        )
        return {"request_id": shared, "lanes": receipts}

    def publisher_count(self, lane):
        pg = self.ctr("postgres")["Id"]
        sql = "SELECT count(*) FROM storage.principals WHERE module='adapter' AND active"
        return int(
            self.d(
                "exec",
                "-u",
                "postgres",
                pg,
                "psql",
                "-XAt",
                "--dbname",
                "ear_preview_" + lane,
                "-c",
                sql,
            )
        )

    def stop(self, *services):
        for service in services:
            c = self.ctr(service, missing=True)
            if c and c["State"]["Running"]:
                self.d("stop", "-t", "45" if service == "api" else "12", c["Id"])

    def cleanup(self):
        for lane in LANES:
            ids = self.d(
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                "status=created",
                "--filter",
                "label=com.docker.compose.project=" + P,
                "--filter",
                "label=com.docker.compose.service=flow-provision-" + lane,
                "--filter",
                "label=com.docker.compose.oneoff=True",
            ).splitlines()
            for id_ in ids:
                req(re.fullmatch(r"[0-9a-f]{64}", id_) is not None, "invalid one-shot container ID")
                self.d("rm", id_)
        for prefix in reversed(TYPES):
            for lane in LANES:
                service = prefix + lane
                self.stop(service)
                c = self.ctr(service, missing=True)
                if c:
                    self.d("rm", c["Id"])
        for lane in LANES:
            net = f"{P}_flow_{lane}"
            if net in self.d("network", "ls", "--format", "{{.Name}}").splitlines():
                n = json.loads(self.d("network", "inspect", net))[0]
                req(
                    n["Labels"]["com.docker.compose.project"] == P and not n["Containers"],
                    "flow network not empty or wrong project; retaining it",
                )
                self.d("network", "rm", n["Id"])

    def up(self, mode, config, service):
        self.dc(
            mode,
            config,
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            "--wait",
            "--wait-timeout",
            "55",
            service,
        )

    def start_retained(self, service):
        c = self.ctr(service)
        if not c["State"]["Running"]:
            self.d("start", c["Id"])

    def rollback_receipt(self):
        for attempt in ("recheck", "resume"):
            if (self.private / f"flow-{attempt}-started.json").exists():
                return self.private / f"flow-{attempt}-rolled-back.json"
        return self.private / "flow-rolled-back.json"

    def rollback(self):
        start = ctl.load(self.private / "cutover-started.json")
        req(
            start["project"] == P and self.ctr("postgres")["Id"] == start["pg"],
            "database changed; unsafe rollback",
        )
        # The listener goes away first, so no new flow task can begin while
        # the isolated workers are stopped. Never delete any queue or DB row.
        self.stop("api", "flow-worker-a", "flow-worker-b", "flow-relay-a", "flow-relay-b")
        for lane in LANES:
            if self.publisher_count(lane):
                req(
                    (self.private / f"policy-ready-{lane}.json").exists(),
                    "publisher may exist without receipt; Storage remains stopped; no reissue",
                )
                self.up("policy", self.old, "storage-" + lane)
            elif self.ctr("storage-" + lane)["Id"] == start["storage"][lane]:
                self.start_retained("storage-" + lane)
            else:
                self.up("stock", self.old, "storage-" + lane)
        if self.ctr("api", missing=True) and self.ctr("api")["Id"] == start["api"]:
            self.start_retained("api")
        else:
            self.up("prior", self.old, "api")
        for lane in LANES:
            self.start_retained("digest-" + lane)
        for _ in range(25):
            try:
                status("GET", "/health/live")
                break
            except (OSError, http.client.HTTPException):
                time.sleep(1)
        self.check_api(self.old, PRIOR)
        self.baseline(self.old, with_flow=False)
        self.cleanup()
        req(
            self.formal() == ctl.load(self.private / "formal-before.json"),
            "outside fingerprints changed",
        )
        ctl.save(self.rollback_receipt(), {"project": P, "utc": datetime.now(UTC).isoformat()})
        log(
            "prior Daily Digest preview restored; original bindings and data retained, "
            "publisher policy preserved"
        )

    def apply(self):
        req(
            not any(self.private.iterdir())
            or set(p.name for p in self.private.iterdir()) <= {"apply.log"},
            "release not fresh; never rerun a partially provisioned release",
        )
        req(
            self.ctr("flow-nats-a", missing=True) is None
            and self.ctr("flow-nats-b", missing=True) is None,
            "broker services already exist",
        )
        prior = self.formal()
        pg = self.ctr("postgres")
        self.preflight()
        ctl.save(self.private / "formal-before.json", prior)
        ctl.save(self.private / "prior-api.json", self.old)
        try:
            self.stage()
            start = {
                "project": P,
                "pg": pg["Id"],
                "api": self.ctr("api")["Id"],
                "storage": {lane: self.ctr("storage-" + lane)["Id"] for lane in LANES},
            }
            ctl.save(self.private / "cutover-started.json", start)
            queue = self.fence()
            ctl.save(self.private / "digest-before.json", queue)
            self.stop("digest-a", "digest-b")
            self.backup()
            self.stop("storage-a", "storage-b")
            bundles = {lane: self.provision(lane) for lane in LANES}
            conf = self.new_api(bundles)
            self.activate(conf, queue, pg, prior)
        except Exception:
            log("apply failed; attempting scoped restoration without removing any publisher policy")
            if (self.private / "cutover-started.json").exists():
                self.rollback()
            else:
                self.cleanup()
                req(self.formal() == prior, "outside fingerprints changed")
            raise

    def activate(self, conf, queue, pg, prior):
        for lane in LANES:
            self.up("flow", conf, "flow-relay-" + lane)
            self.up("flow", conf, "storage-" + lane)
        self.up("flow", conf, "api")
        for lane in LANES:
            self.start_retained("digest-" + lane)
            self.up("flow", conf, "flow-worker-" + lane)
        self.verify_topology(conf)
        req(queue == self.queue(), "Daily Digest history/settings changed across cutover")
        result = self.acceptance(conf)
        self.verify_topology(conf)
        pg_after = self.ctr("postgres")
        req(
            all(pg[k] == pg_after[k] for k in ("Id", "Image", "RestartCount"))
            and pg["State"]["StartedAt"] == pg_after["State"]["StartedAt"],
            "PostgreSQL restarted or changed",
        )
        req(self.formal() == prior, "outside fingerprints changed")
        req(
            all(
                interactions.hashlib.sha256((self.state / name).read_bytes()).hexdigest()
                == expected
                for name, expected in self.old_hashes.items()
            ),
            "prior state changed",
        )
        ctl.save(self.private / "formal-after.json", self.formal())
        ctl.save(
            self.private / "flow-active.json",
            {
                "project": P,
                "port": 18286,
                "utc": datetime.now(UTC).isoformat(),
                "api_image": API,
                "storage_image": STORAGE,
                "broker_image": NATS,
                "postgres_image": PG,
                "containers": {
                    s: self.ctr(s)["Id"]
                    for s in (*OLD, *(prefix + lane for prefix in TYPES for lane in LANES))
                },
                "acceptance": result,
            },
        )
        log(
            "recording flow active; outside and PostgreSQL fingerprints unchanged; "
            "distinct marker saved"
        )

    def recheck(self):
        # The first resume verified topology but rejected a task-only module's
        # null settings. Require no intervening flow work before one recheck.
        req(
            (self.private / "flow-resume-rolled-back.json").is_file(),
            "recheck requires a confirmed prior resume rollback",
        )
        check = """
import sqlite3
from pathlib import Path
for lane in 'ab':
    db=Path(f'/state/interactions-{lane}/recording_demo/interactions.sqlite3')
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as c:
        assert c.execute('SELECT count(*) FROM jobs').fetchone()==(0,)
        assert c.execute('SELECT values_json FROM settings').fetchone()==('{}',)
"""
        self.sandbox(check, mounts=self.queue_mounts(True))
        pg = self.ctr("postgres")["Id"]
        for lane in LANES:
            from flow_worker import Settings

            settings = Settings(
                lane,
                Path("/state/preview-flow"),
                datetime.fromisoformat(FIXTURE_START),
                8,
                "http://127.0.0.1:8000",
                "",
                "",
                "",
                "",
            )
            # A worker may seed only the deterministic rule before its first task.
            originals = {
                f"019a0000-0000-7000-8000-0000000000{lane}1|extraction|activity|1",
                f"019a0000-0000-7000-8000-0000000000{lane}2|extraction|artifact|1",
            }
            rows = self.d(
                "exec",
                "-u",
                "postgres",
                pg,
                "psql",
                "-XAt",
                "--dbname",
                "ear_preview_" + lane,
                "-c",
                "SELECT id,module,data_type,current_seq FROM storage.identity",
            )
            allowed = originals | {f"{settings.identity('rule')}|extraction|rule|1"}
            req(
                originals <= set(rows.splitlines()) <= allowed,
                "unexpected Storage records exist; recheck refused",
            )
        self.resume(attempt="recheck")

    def resume(self, *, attempt="resume"):
        req(
            (self.private / "flow-rolled-back.json").is_file()
            and not (self.private / f"flow-{attempt}-started.json").exists()
            and not (self.private / "flow-active.json").exists(),
            "resume only once after a pre-acceptance rollback with complete receipts",
        )
        conf = ctl.load(self.private / "active-api.json")
        pg = self.ctr("postgres")
        prior = ctl.load(self.private / "formal-before.json")
        req(self.formal() == prior, "outside fingerprint changed; review before resume")
        req(
            pg["Id"] == ctl.load(self.private / "cutover-started.json")["pg"],
            "database instance changed",
        )
        self.check_api(self.old, PRIOR)
        self.baseline(self.old, with_flow=False)
        for lane in LANES:
            req(
                ctl.load(self.private / f"policy-ready-{lane}.json") == {"lane": lane}
                and self.publisher_count(lane) == 1,
                "verified policy required to resume",
            )
            receipt = ctl.load(self.private / f"provision-{lane}.json")
            account = next(
                a
                for a in conf["accounts"]
                if a["storage_url"] == receipt["api_binding"]["storage_url"]
            )
            req(
                receipt["lane"] == lane
                and account["bindings"][0]["storage_token"]
                == receipt["api_binding"]["storage_token"],
                "active binding no longer matches retained receipt",
            )
        ctl.save(self.private / f"flow-{attempt}-started.json", {"project": P, "pg": pg["Id"]})
        try:
            for lane in LANES:
                req(
                    self.ctr("flow-nats-" + lane, missing=True) is None,
                    "unexpected broker before resume",
                )
                self.up("flow", conf, "flow-nats-" + lane)
                self.broker_check(lane)
                self.broker_stream(lane)
            log("both existing isolated brokers and exact streams verified; no DB issuance")
            queue = self.fence()
            ctl.save(self.private / f"digest-before-{attempt}.json", queue)
            self.stop("digest-a", "digest-b", "storage-a", "storage-b")
            self.activate(conf, queue, pg, prior)
        except Exception:
            log("resume failed; restoring prior preview and retaining publisher policy")
            self.rollback()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("preflight", "apply", "resume", "recheck", "rollback", "verify")
    )
    action = parser.parse_args().action
    os.umask(0o077)
    state = ROOT / "state"
    ctl.private_dir(state)
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        release = Release()
        if action == "verify":
            req(
                (release.private / "flow-active.json").is_file()
                and not release.rollback_receipt().exists(),
                "flow not active",
            )
            release.verify_topology(ctl.load(release.private / "active-api.json"))
        else:
            if action == "apply":
                req(
                    not (release.private / "cutover-started.json").exists(),
                    "cutover already attempted",
                )
            if action == "rollback":
                req(
                    not release.rollback_receipt().exists(),
                    "rollback already recorded",
                )
            getattr(release, action)()
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (ctl.Refused, __import__("interaction_probe").ProbeFailure) as exc:
        sys.exit(str(exc))
    except Exception as exc:
        sys.exit(f"flow operator failed ({type(exc).__name__}); private state retained")
