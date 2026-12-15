#!/usr/bin/env python3
"""Prepare and verify a new private managed Ear installation. No public listeners."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO / "deploy/account-runtime"))
PY = "/app/.venv/bin/python"
API_CONFIG = "/ear-c32/api-config/api.json"
PUBLIC = "http://127.0.0.1:18186"
DEVICE_IMAGE_REQUIRED = (
    "device module needs a reviewed device_worker_image (sha256 ID or registry/repo@sha256:digest) "
    "or an authorized --earlink-checkout for the maintainer build; no public image is assumed. "
    "Set device_exchange=false only for a core-only generation."
)
PG = "postgres@sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24"
NATS = "nats@sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
_DEVICE_KEYS = {
    "EAR_API_DEVICE_MODULE_DIR",
    "EAR_API_DEVICE_SOCKET_CONFIG",
    "EAR_API_DEVICE_EXCHANGE_CONFIG",
    "EAR_API_DEVICE_REWRITTEN_INGRESS",
}
_MODULE_ENV = (
    "EAR_API_DEVICE_SOCKET_CONFIG=/ear-c32/api-config/device-socket.json",
    "EAR_API_DEVICE_MODULE_DIR=/ear-c32/api-run/device-module",
)
DIRS = ("directory", "registry", "resources", "policy", "api-config", "api-run")
BOOT = """from pathlib import Path
import os,json
from ear_api.account_directory import AccountDirectory
os.umask(0o077)
p=Path('/bootstrap/owner.json')
with p.open('x') as f:
    a=AccountDirectory(Path('/ear-c32/directory/accounts.json')).bootstrap(subject='owner')
    json.dump({'subject':a.account.subject,'credential':a.credential.get_secret_value()},f)
    f.flush();os.fsync(f.fileno())
"""
SERVE = (
    "from ear_api.cli import _load_config;"
    "from ear_api.multiuser import MultiuserSettings,create_multiuser_app;import uvicorn;"
    "s=MultiuserSettings.model_validate(_load_config('/ear-c32/api-config/api.json'));"
    "uvicorn.run(create_multiuser_app(s),uds='/ear-c32/api-run/api.sock',access_log=False,"
    "log_level='warning',proxy_headers=False,ws='none')"
)
HC = (
    PY
    + ''' -IB -c "import httpx;c=httpx.Client(transport=httpx.HTTPTransport(uds='/ear-c32/api-run/api.sock'));c.get('http://127.0.0.1:18186/health/live').raise_for_status()"'''
)
BASE = [
    "--network=none",
    "--read-only",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges:true",
    "--pids-limit=128",
]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def origin(value, *, base=False):
    u = urlsplit(value)
    require(
        u.scheme == "https"
        and u.hostname
        and not u.username
        and not u.password
        and not u.query
        and not u.fragment
        and (base or not u.path),
        "expected HTTPS origin (no credentials, query or fragment)",
    )
    return value


def config(site):
    require(
        1 <= len(site["model_bases"]) <= 32,
        "specify at least one approved HTTPS --model-base; no API key is needed for installation",
    )
    server = {"public_origin": PUBLIC}
    if site["external_origin"]:
        server["external_https_origin"] = origin(site["external_origin"])
    return dict(
        mode="production",
        managed_accounts_only=True,
        accounts=[],
        server=server,
        account_directory_file="/ear-c32/directory/accounts.json",
        managed_runtime_directory="/ear-c32/registry",
        managed_runtime_resources_directory="/ear-c32/resources",
        managed_storage_socket_directory="/ear-c32/storage-sockets",
        account_module_settings_directory="/ear-c32/policy",
        approved_model_base_urls=[origin(x, base=True) for x in site["model_bases"]],
    )


def worker_selector(value):
    # Trust the reviewed site/operator to select bytes, never accept tags or a URL,
    # credentials, query parameters, CLI options, implicit registry or mutable refs.
    return (
        isinstance(value, str)
        and len(value) <= 255
        and re.fullmatch(
            r"(?:(?:[a-z0-9]+(?:[.-][a-z0-9]+)+)/[a-z0-9]+(?:[._/-][a-z0-9]+)*@)?sha256:[a-f0-9]{64}",
            value,
        )
        is not None
    )


def check_state_path(root):
    require(
        root.is_absolute()
        and root == root.resolve()
        and root.parent == Path.home()
        and re.fullmatch(r"[a-z][a-z0-9-]{1,48}", root.name),
        "state must be a direct, canonical child of the operator home, e.g. ~/ear-production",
    )
    require(root.name != "ear-c32-clean", "reserved legacy installation path")
    managed = root.parent.stat()
    require(
        managed.st_uid == os.getuid() and not managed.st_mode & 0o022,
        "operator home ownership/mode invalid",
    )


def site_inputs(args, *, installed=None) -> dict:
    root = args.state
    check_state_path(root)
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    require(
        not args.api_image or re.fullmatch("sha256:[0-9a-f]{64}", args.api_image),
        "--api-image accepts an immutable local image ID only",
    )
    ports = getattr(args, "reserved_ports", [22, 80, 443])
    require(
        isinstance(ports, list) and all(type(n) is int and 1 <= n <= 65535 for n in ports),
        "invalid reserved_ports",
    )
    device = getattr(args, "device_exchange", None)
    worker = getattr(args, "device_worker_image", None)
    checkout = getattr(args, "earlink_checkout", None)
    if device is None:
        # Only a new generation gets the new default. A protected legacy receipt
        # without the field is a core-only generation, even without HTTPS.
        device = installed is None or installed.get("device_exchange") is True
    require(type(device) is bool, "device_exchange must be a boolean")
    require(device or checkout is None, "device_exchange=false conflicts with --earlink-checkout")
    require(
        worker is None or (device and worker_selector(worker)),
        "invalid immutable device worker image",
    )
    profile = getattr(args, "lifecycle_profile", None)
    require(
        profile in (None, "account-purge-v1", "account-purge-earlink-v1"),
        "invalid lifecycle_profile",
    )
    require(
        not profile or device == (profile == "account-purge-earlink-v1"),
        "lifecycle profile and device composition disagree: account-purge-v1 requires "
        "device_exchange=false; use account-purge-earlink-v1 with devices",
    )
    if device and installed is None:
        require(worker or checkout, DEVICE_IMAGE_REQUIRED)
        require(not (worker and checkout), "select one device module source")
        if checkout is not None:
            require(Path(checkout).is_dir(), "--earlink-checkout requires an existing directory")
    require(not device or args.external_origin, "device exchange requires an external HTTPS origin")
    return dict(
        **({"lifecycle_profile": profile} if profile else {}),
        **(
            {"device_exchange": True, **({"device_worker_image": worker} if worker else {})}
            if device
            else {}
        ),
        version=1,
        reserved_ports=sorted(set(ports)),
        root=str(root),
        name=name,
        external_origin=args.external_origin,
        model_bases=sorted(set(args.model_base)),
        api_image=args.api_image,
        docker_socket=str(args.docker_socket),
    )


def run(argv, *, data=None, env=None):
    p = subprocess.run(list(map(str, argv)), input=data, text=True, capture_output=True, env=env)
    # A child can include credentials in output. Never print its argv or error stream.
    operation = next(
        (
            x
            for x in argv[1:4]
            if x in ("build", "pull", "run", "create", "start", "info", "inspect", "image", "exec")
        ),
        "command",
    )
    require(p.returncode == 0, f"{Path(argv[0]).name}: {operation} failed (exit {p.returncode})")
    return p.stdout.strip()


def user_unit_absent(name):
    # Only this read-only query may interpret systemd's EXIT_UNKNOWN (4).
    p = subprocess.run(
        ["/usr/bin/systemctl", "--user", "show", "--property=LoadState", "--value", name],
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
    )
    return p.returncode in (0, 4) and p.stdout.strip() == "not-found"


def mount(p, target, ro=False):
    return ["--mount", f"type=bind,source={p},target={target}" + (",readonly" if ro else "")]


def write_new(path, value):
    parent = os.open(path.parent, os.O_NOFOLLOW | os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(
            path.name, os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent
        )
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.fsync(parent)
    finally:
        os.close(parent)


def read_private(path):
    s = path.lstat()
    require(
        stat.S_ISREG(s.st_mode)
        and s.st_uid == os.getuid()
        and stat.S_IMODE(s.st_mode) == 0o600
        and s.st_nlink == 1,
        "untrusted receipt",
    )
    return json.loads(path.read_bytes())


def check_live(docker, name, ident, image, label, profile=None, device_root=None):
    info = json.loads(docker("inspect", "--type=container", name))[0]
    hc = info["HostConfig"]
    require(
        info["Id"] == ident
        and info["Image"] == image
        and info["Config"]["Labels"].get("ear.fresh.generation") == label,
        "container identity drift",
    )
    require(
        hc["NetworkMode"] == "none"
        and not hc["PortBindings"]
        and hc["ReadonlyRootfs"]
        and not hc["Privileged"]
        and hc["CapDrop"] == ["ALL"]
        and not hc["CapAdd"]
        and "no-new-privileges:true" in hc["SecurityOpt"],
        "private boundary drift",
    )
    if name == label + "-api":
        # Legacy images may omit this opt-in. Never adopt a live process configured
        # to revoke accounts and enqueue destructive work the v2 host cannot finish.
        env = info["Config"]["Env"] or []
        require(
            isinstance(env, list) and all(isinstance(value, str) for value in env),
            "invalid API container environment",
        )
        flags = [value for value in env if value.partition("=")[0] == "EAR_API_ACCOUNT_PURGE"]
        profiles = [v for v in env if v.partition("=")[0] == "EAR_API_LIFECYCLE_PROFILE"]
        device_env = sorted(v for v in env if v.partition("=")[0] in _DEVICE_KEYS)
        require(
            device_env == (sorted(_MODULE_ENV) if device_root is not None else [])
            and (
                profile is None
                or (device_root is not None) == (profile == "account-purge-earlink-v1")
            ),
            "unexpected API device wiring",
        )
        if device_root is not None:
            # No alternate RPC, account directory, mutable config or unreviewed extra bind.
            expected = {
                "/ear-c32/" + n: (str(device_root / "private/mapped" / n), n != "api-config")
                for n in DIRS
            }
            expected["/ear-c32/storage-sockets"] = (
                str(device_root / "private/storage-sockets"),
                False,
            )
            expected["/ear-c32/device-rpc"] = (
                str(device_root / "private/mapped/device-rpc"),
                False,
            )
            mounts = info["Mounts"]
            require(
                len(mounts) == len(expected)
                and all(m["Type"] == "bind" for m in mounts)
                and {m["Destination"]: (m["Source"], m["RW"]) for m in mounts} == expected,
                "unexpected device generation API binds",
            )
        if profile in ("account-purge-v1", "account-purge-earlink-v1"):
            require(
                flags == ["EAR_API_ACCOUNT_PURGE=1"]
                and profiles == ["EAR_API_LIFECYCLE_PROFILE=" + profile],
                "incompatible account purge environment",
            )
        else:
            require(
                profile is None
                and not profiles
                and (flags == ["EAR_API_ACCOUNT_PURGE=0"] or (device_root is None and not flags)),
                "unexpected API purge flag",
            )
    require(
        info["State"]["Running"] and info["State"]["Health"]["Status"] == "healthy",
        "not running healthy",
    )


def core(docker, site, root, cfg):
    name = site["name"]
    api = site["api_image"]
    profile = site.get("lifecycle_profile")
    require(
        not profile or bool(site.get("device_exchange")) == (profile == "account-purge-earlink-v1"),
        "incompatible genesis profiles",
    )
    for image in (PG, NATS):
        # Permit an offline install with the exact reviewed digest already cached.
        try:
            refs = docker("image", "inspect", "--format", "{{json .RepoDigests}}", image)
        except ValueError:
            docker("pull", image)
            refs = docker("image", "inspect", "--format", "{{json .RepoDigests}}", image)
        require(image in json.loads(refs), "expected pinned image digest missing")
    if not api:
        build_config = root / "host/build-client"
        build_config.mkdir(mode=0o700, exist_ok=True)
        try:
            docker("buildx", "version")
        except ValueError as e:
            raise ValueError(
                "source builds require the system Buildx plugin; offline installs can pin api_image"
            ) from e
        iid = build_config / "api.iid"
        docker(
            "buildx",
            "build",
            "--load",
            "--platform",
            "linux/amd64",
            "-f",
            REPO / "deploy/Dockerfile.api",
            "--iidfile",
            iid,
            REPO,
        )
        selector = iid.read_text().strip()
        require(re.fullmatch("sha256:[0-9a-f]{64}", selector), "invalid built image ID")
        api = docker("image", "inspect", "--format", "{{.Id}}", selector)
    require(
        docker("image", "inspect", "--format", "{{.Config.User}}", api) == "10001:10001",
        "unexpected API image identity",
    )
    if site.get("device_exchange"):
        # Reject an older API-only image before creating the business data plane.
        docker(
            "run",
            "--rm",
            *BASE,
            "--entrypoint",
            PY,
            api,
            "-IB",
            "-c",
            "import qrcode;from ear_api.device_module import DeviceModule;"
            "from ear_api.device_config import configured_socket_exchange;"
            "from ear_api.device_socket import SocketExchange;"
            "assert callable(SocketExchange.require_ready)",
        )
    if profile or site.get("device_exchange"):
        # Reject device configuration inherited from an image BEFORE first use.
        env = json.loads(docker("image", "inspect", "--format", "{{json .Config.Env}}", api)) or []
        require(
            isinstance(env, list)
            and all(isinstance(v, str) and v.partition("=")[0] not in _DEVICE_KEYS for v in env),
            "device configuration incompatible with this genesis",
        )
    # Existing runtime verifier explicitly requires these rootless UID/GID maps.
    code = (
        "from pathlib import Path\nfor n in ('uid_map','gid_map'):\n"
        " print(' '.join((Path('/proc/self')/n).read_text().split()))"
    )
    maps = docker("run", "--rm", *BASE, "--entrypoint", PY, api, "-IB", "-c", code)
    require(
        maps.splitlines() == ["0 1000 1 1 100000 65536"] * 2, "unsupported mapped UID/GID ranges"
    )
    # Mount only fresh business directories, not the host control or its lock.
    staging = root / "private"
    staging.mkdir()
    docker(
        "run",
        "--rm",
        "-i",
        *BASE,
        "--user=0:0",
        "--cap-add=CHOWN",
        "--cap-add=DAC_OVERRIDE",
        "--entrypoint",
        PY,
        *mount(staging, "/new"),
        *mount(HERE / "container_setup.py", "/setup.py", True),
        api,
        "-IB",
        "/setup.py",
        *([profile] if profile else ["device-exchange"] if site.get("device_exchange") else []),
        data=json.dumps(cfg),
    )
    mapped = staging / "mapped"
    pg = staging / "pg"
    common = [
        "--pull=never",
        *BASE,
        "--memory=512m",
        "--restart=unless-stopped",
        "--label=ear.fresh.generation=" + name,
    ]
    containers = {}
    pg_id = docker("image", "inspect", "--format", "{{.Id}}", PG)
    containers["pg"] = (
        docker(
            "create",
            *common,
            "--name",
            name + "-pg",
            "--user=70:70",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=16m",
            "--env=POSTGRES_PASSWORD_FILE=/run/pg-password",
            "--env=POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256",
            *mount(pg / "data", "/var/lib/postgresql/data"),
            *mount(pg / "run", "/var/run/postgresql"),
            *mount(pg / "secrets/password", "/run/pg-password", True),
            "--health-cmd=pg_isready -q -U postgres",
            "--health-interval=3s",
            pg_id,
            "postgres",
            "-c",
            "listen_addresses=",
        ),
        pg_id,
    )
    docker(
        "run",
        "--rm",
        *BASE,
        "--user=10001:10001",
        "--entrypoint",
        PY,
        *mount(mapped / "directory", "/ear-c32/directory"),
        *mount(mapped / "bootstrap", "/bootstrap"),
        api,
        "-IB",
        "-c",
        BOOT,
    )
    mounts = [a for n in DIRS for a in mount(mapped / n, "/ear-c32/" + n, n == "api-config")]
    if site.get("device_exchange"):
        mounts += mount(mapped / "device-rpc", "/ear-c32/device-rpc", True)
        mounts += ["--env=" + value for value in _MODULE_ENV]
    containers["api"] = (
        docker(
            "create",
            *common,
            "--name",
            name + "-api",
            "--user=10001:10001",
            *(
                [
                    "--env=EAR_API_ACCOUNT_PURGE=1",
                    "--env=EAR_API_LIFECYCLE_PROFILE=" + profile,
                ]
                if profile
                else ["--env=EAR_API_ACCOUNT_PURGE=0"]
            ),
            "--entrypoint",
            PY,
            *mounts,
            *mount(staging / "storage-sockets", "/ear-c32/storage-sockets", True),
            "--health-cmd=" + HC,
            "--health-interval=3s",
            api,
            "-I",
            "-B",
            "-c",
            SERVE,
            "serve-multiuser",
            "--config",
            API_CONFIG,
        ),
        api,
    )
    for role, (ident, image) in containers.items():
        docker("start", ident)
        for _ in range(60):
            if docker("inspect", "--format", "{{.State.Health.Status}}", ident) == "healthy":
                break
            time.sleep(1)
        check_live(
            docker,
            name + "-" + role,
            ident,
            image,
            name,
            profile,
            root if site.get("device_exchange") else None,
        )
    # A healthy login page is not proof that the freshly issued owner can authenticate.
    login_probe = """from pathlib import Path
import httpx,json
credential=json.loads(Path('/bootstrap/owner.json').read_bytes())['credential']
with httpx.Client(transport=httpx.HTTPTransport(uds='/api/api.sock'),
                  base_url='http://127.0.0.1:18186',trust_env=False) as c:
 if c.get('/v1/me').status_code!=401:raise SystemExit(2)
 reply=c.get('/v1/me',headers={'Authorization':'Bearer '+credential})
 if reply.status_code!=200 or reply.json()!={'subject':'owner','role':'admin'}:raise SystemExit(3)
 account_list=c.get('/v1/settings/accounts',headers={'Authorization':'Bearer '+credential})
 if account_list.status_code!=200 or account_list.json().get('purge_enabled',False) is not False:
  raise SystemExit(4)
"""
    docker(
        "run",
        "--rm",
        *BASE,
        "--user=10001:10001",
        "--entrypoint",
        PY,
        *mount(mapped / "api-run", "/api", True),
        *mount(mapped / "bootstrap", "/bootstrap", True),
        api,
        "-IB",
        "-c",
        login_probe,
    )
    return containers


def check_checkout(checkout):
    # Reject an unrelated/incomplete clone before creating an interrupted generation.
    # Do not fetch missing objects, invoke credential helpers or echo Git diagnostics.
    # The build still validates the full exported package against its pinned SHA-256.
    import build_device_image as builder

    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-C",
            checkout,
            "rev-parse",
            "--verify",
            f"{builder.PIN}:examples/pc",
        ],
        env={"PATH": "/usr/bin:/bin", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    require(
        result.returncode == 0 and result.stdout.strip() == builder.TREE.encode("ascii"),
        "--earlink-checkout must contain the reviewed EarLink revision",
    )


def check_operator_socket(sock):
    require(
        os.getuid() == os.getgid() == 1000,
        "current mapped backend requires operator uid/gid 1000",
    )
    require(
        sock.is_absolute()
        and sock == sock.resolve()
        and stat.S_ISSOCK(sock.lstat().st_mode)
        and sock.stat().st_uid == os.getuid(),
        "expected an operator-owned rootless Unix socket",
    )


def plan(site, *, existing):
    creates = ["private PostgreSQL", "managed Web/API", "owner credential", "host execution lock"]
    if site.get("device_exchange"):
        creates.append("EarLink device module")
    return {
        "stage": "plan",
        "site": site,
        "creates": [] if existing else creates,
        "device_module_packaged": bool(site.get("device_exchange")),
        "device_module_enabled": None if existing and site.get("device_exchange") else False,
        "starts_account_workers": False,
        "publishes_ports": False,
    }


def main(args):
    if args.action == "bootstrap":
        # Each persisted stage owns its own lock. Restart uses the very same checks.
        def stage(action):
            return main(argparse.Namespace(**{**vars(args), "action": action}))

        installed = stage("install")
        if os.path.lexists(args.state / "host/account-service.json"):
            return {"install": installed, "accounts": stage("enable-accounts")}
        return {"install": installed, "prepare-runtime": stage("prepare-runtime")}
    root = args.state
    checkout = getattr(args, "earlink_checkout", None)
    selected = getattr(args, "worker_image", None)
    if args.action == "update-device-worker":
        require(selected is None or worker_selector(selected), "invalid candidate worker image")
        require(selected or checkout, DEVICE_IMAGE_REQUIRED)
        require(
            not (selected and checkout), "select either the candidate image or the maintainer build"
        )
    else:
        require(selected is None, "--worker-image requires update-device-worker")
    # Validate the source choice before creating state or consulting Docker. Never
    # switch from verification to creation if an existing state disappears.
    new_inputs = None
    if os.path.lexists(root):
        check_state_path(root)
    else:
        require(args.action in ("plan", "install"), "no existing installation to verify or update")
        new_site = site_inputs(args)
        new_inputs = new_site, config(new_site)
        if args.action == "plan":
            return plan(new_site, existing=False)
    sys.path.insert(0, str(HERE))
    if new_inputs is not None and checkout is not None:
        check_checkout(checkout)
    sock = args.docker_socket
    if args.action != "plan":
        check_operator_socket(sock)
        os.umask(0o077)
    created = new_inputs is not None
    if created:
        root.mkdir(mode=0o700)
    s = root.lstat()
    require(
        stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode) == 0o700,
        "untrusted state root",
    )
    fd = os.open(root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if new_inputs is not None:
            site, cfg = new_inputs
            receipt = {}
        else:
            require(
                (root / "installed.json").exists(),
                "unmanaged or interrupted installation: no state will be adopted or reset",
            )
            receipt = read_private(root / "installed.json")
            require(
                isinstance(receipt, dict)
                and isinstance(receipt.get("site"), dict)
                and (
                    "device_exchange" not in receipt["site"]
                    or receipt["site"]["device_exchange"] is True
                ),
                "invalid installed site receipt",
            )
            site = site_inputs(args, installed=receipt["site"])
            require(receipt["site"] == site, "site settings changed; refusing in-place replacement")
            cfg = config(site)
            if args.action == "plan":
                return plan(site, existing=True)
        from client import target
        from fresh_docker_target import capture_fresh_docker
        from offline_execution_lock import fresh_lock_fields, initialize_fresh_lock

        host = root / "host"
        lock = None
        if created:
            host.mkdir()
            lock = initialize_fresh_lock(host)
            cli, pinned = target(host, args.docker, sock, None)
        else:
            if args.action == "update-device-worker":
                require(site.get("device_exchange"), "generation has no device module composition")
            fresh_lock_fields(host, receipt["lock"])
            cli, pinned = target(host, args.docker, sock, receipt["docker"])

        def docker(*a, data=None):
            fields = pinned["target"]

            def check():
                require(
                    capture_fresh_docker(cli, sock, fields["daemon_name"]) == fields,
                    "Docker endpoint drift",
                )

            check()
            out = run(
                [
                    cli,
                    "--config",
                    str(host / "build-client") if a[0] == "buildx" else "/proc/self/fd",
                    "--host",
                    "unix://" + str(sock),
                    *a,
                ],
                data=data,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(Path.home()),
                    "LANG": "C",
                    "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                },
            )
            check()
            return out

        require(
            docker("info", "--format", "{{.Name}}") == pinned["target"]["daemon_name"]
            and "name=rootless"
            in json.loads(docker("info", "--format", "{{json .SecurityOptions}}")),
            "expected the local rootless daemon",
        )
        worker_image = None
        if created and site.get("device_exchange"):
            import device_install

            worker_image = device_install.image(
                docker, root, sys.modules[__name__], site.get("device_worker_image"), checkout
            )
            if site.get("lifecycle_profile") == "account-purge-earlink-v1":
                device_install.require_managed_image(docker, sys.modules[__name__], worker_image)
        if not created:
            require(set(receipt["containers"]) == {"api", "pg"}, "invalid set of pinned services")
            for role, (ident, image) in receipt["containers"].items():
                check_live(
                    docker,
                    site["name"] + "-" + role,
                    ident,
                    image,
                    site["name"],
                    site.get("lifecycle_profile"),
                    root if site.get("device_exchange") else None,
                )
        else:
            require(
                not docker("ps", "-aq", "--filter", "name=^/" + site["name"] + "-(api|pg)$"),
                "existing container name collision",
            )
            write_new(host / "inventory.json", {"version": 1, "enabled": False})
            for n in ("lanes", "slot"):
                (host / n).mkdir()
            containers = core(docker, site, root, cfg)
            receipt = dict(site=site, containers=containers, lock=lock, docker=pinned)
            write_new(root / "installed.json", receipt)
            os.fsync(fd)
        module = None
        if site.get("device_exchange") and args.action in (
            "install",
            "verify",
            "update-device-worker",
        ):
            import device_install

            if created:
                device_install.install(docker, root, receipt, sys.modules[__name__], worker_image)
            module = device_install.verify(docker, root, receipt, sys.modules[__name__])
            if args.action == "update-device-worker":
                return device_install.update(
                    docker, root, receipt, sys.modules[__name__], selected, checkout
                )
        if args.action == "enable-accounts":
            from accounts import activate

            result = activate(root, receipt, args.recording_contract, docker, sys.modules[__name__])
            if site.get("lifecycle_profile"):
                from lifecycle_profile import activate_purge

                result["account_purge"] = activate_purge(
                    root, receipt, docker, sys.modules[__name__]
                )
            return result
        if args.action == "prepare-runtime":
            from offline_execution_lock import acquire_fresh_lock

            sys.path.insert(0, str(HERE))
            from release import prepare

            host = root / "host"
            binding_lock = receipt["lock"]
            if not isinstance(binding_lock, dict):
                raise ValueError("invalid lock receipt")
            held = acquire_fresh_lock(host, binding_lock)
            if held is None:
                raise ValueError("host execution is busy; no changes made")
            try:
                require(
                    read_private(host / "inventory.json") == {"version": 1, "enabled": False}
                    and not any((host / "lanes").iterdir())
                    and not any((host / "slot").iterdir()),
                    "requires a disabled, unused generation",
                )
                from runtime_files import prepare_metadata

                result = prepare(REPO, root, run)
                result.update(
                    prepare_metadata(root, receipt, cfg, cli, docker, sys.modules[__name__])
                )
                from pg_transport import ensure

                result["private_postgres"] = ensure(root, receipt, docker, sys.modules[__name__])
                from host_bundle import prepare as admin_package

                result["host_enrollment"] = admin_package(
                    REPO, root, site, result["private_postgres"]["loopback_port"]
                )
                return result
            finally:
                os.close(held)
        return {
            "stage": "private-core-healthy",
            "device_exchange": module,
            "state": str(root),
            "account_runtime": "not admitted by this command",
            "public_listener": False,
        }
    finally:
        os.close(fd)


def load_site(args):
    if args.site is None:
        return args
    values = json.loads(args.site.read_text())
    allowed = {
        "state",
        "external_origin",
        "model_base",
        "docker_socket",
        "api_image",
        "device_exchange",
        "device_worker_image",
        "reserved_ports",
        "lifecycle_profile",
    }
    if not isinstance(values, dict) or values.keys() - allowed:
        raise ValueError("unknown site settings")
    for key, value in values.items():
        if key == "device_exchange":
            require(type(value) is bool, "device_exchange must be a boolean")
        elif key == "reserved_ports":
            require(isinstance(value, list), "reserved_ports must be a list")
        elif key == "model_base":
            require(
                type(value) is list and all(isinstance(s, str) for s in value),
                "model_base must be a list of HTTPS URLs",
            )
        else:
            require(isinstance(value, str) and value, "expected a nonempty site setting")
        if key in ("state", "docker_socket"):
            if not isinstance(value, str):
                raise ValueError("expected a path string")
            value = Path(value).expanduser()
        setattr(args, key, value)
    return args


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "plan",
            "bootstrap",
            "install",
            "verify",
            "prepare-runtime",
            "enable-accounts",
            "update-device-worker",
        ),
    )
    parser.add_argument("--state", type=Path, default=Path.home() / "ear-production")
    parser.add_argument(
        "--site",
        type=Path,
        help="JSON site settings; no secrets. Its values override matching flags.",
    )
    parser.add_argument(
        "--recording-contract",
        type=Path,
        help="independently reviewed private software profile for account enrollment",
    )
    parser.add_argument(
        "--worker-image",
        help="only update-device-worker: reviewed immutable image ID, else build from checkout",
    )
    parser.add_argument(
        "--earlink-checkout",
        type=Path,
        help="maintainer build only: authorized clone containing pinned SDK; not a runtime mount",
    )
    parser.add_argument(
        "--no-device-exchange",
        dest="device_exchange",
        action="store_false",
        default=None,
        help="explicit core-only opt-out (equivalent to device_exchange=false in --site)",
    )
    parser.add_argument("--external-origin")
    parser.add_argument("--model-base", action="append", default=[])
    parser.add_argument("--docker", default="docker")
    parser.add_argument(
        "--docker-socket", type=Path, default=Path(f"/run/user/{os.getuid()}/docker.sock")
    )
    parser.add_argument(
        "--api-image",
        help="optional trusted locally built API image ID (otherwise build from checkout)",
    )
    try:
        print(json.dumps(main(load_site(parser.parse_args())), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, RuntimeError) as exc:
        print("fresh-host: " + str(exc), file=sys.stderr)
        sys.exit(2)
