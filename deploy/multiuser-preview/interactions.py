"""In-place interaction upgrade for an existing, synthetic preview only (via ctl.py)."""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path

PORT = 18286
ORIGIN = f"http://127.0.0.1:{PORT}"
HERE = Path(__file__).resolve().parent
CATALOG = HERE / "catalog"
PACKAGE = CATALOG / "daily_digest"
MARKER = "interactions-upgrade.json"
SIDES = ("a", "b")
WORKERS = ("digest-a", "digest-b")
MODULE = "daily_digest"
WORKER_SECRET = "/run/secrets/interaction_caller_token"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LOCAL_VOLUME_LABEL = "ear.preview.interactions"

# Run only in a disposable no-network container, on one verified named volume.
# Root inside the rootless user namespace is needed only for initial ownership.
PROVISION = """
import os, stat
from pathlib import Path
root = Path('/data')
module = root / 'daily_digest'
assert {p.name for p in root.iterdir()} <= {module.name}
assert root.stat().st_uid in (0, 10001)
if root.stat().st_uid == 0:
    module.mkdir(mode=0o700, exist_ok=True)
    info = module.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid in (0, 10001)
    assert not any(module.iterdir())
    for p in (module, root):
        p.chmod(0o700)
        os.chown(p, 10001, 10001, follow_symlinks=False)
for p in (root, module):
    info = p.lstat()
    assert stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
    assert (info.st_uid, info.st_gid) == (10001, 10001)
"""
CHECK_FEATURES = """
import inspect
from ear_api.multiuser import MultiuserSettings
from ear_module_sdk import ModuleContext, ModuleInteractions
assert 'interaction_callers' in MultiuserSettings.model_fields
assert {'interaction_caller_url', 'interaction_caller_token', 'interaction_caller_host'} <= set(
    inspect.signature(ModuleContext.connect).parameters
)
assert hasattr(ModuleContext, 'tasks')
assert hasattr(ModuleInteractions, 'claim_remote')
assert hasattr(ModuleInteractions, 'complete_remote')
"""
INITIALIZE_OWNER = """
import json, os, sys
from ear_api.multiuser import MultiuserSettings
from ear_module_sdk import ModuleContext
os.umask(0o077)
s = MultiuserSettings.model_validate(json.load(sys.stdin))
# Worker-aware startup validates the stores, so load the same manifest without
# worker bindings first, then validate the complete configuration after initialize.
catalog = s.model_copy(update={'interaction_callers': ()}).load_interaction_catalog()
assert {name for name, item in catalog.items() if item.external} == {'daily_digest'}
interaction = catalog['daily_digest'].manifest.interaction
assert interaction is not None and interaction.job_fields is not None
paths = s.interaction_paths()
defaults = {name: field.default for name, field in interaction.settings.items()}
for account in s.accounts:
    path = paths.module(account.bindings[0].subject, 'daily_digest')
    assert path is not None
    with ModuleContext.connect('daily_digest', interaction_directory=path) as ctx:
        ctx.interactions.initialize(defaults)
s.load_interaction_catalog(paths=paths)
"""


def digest(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def image_id(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def pin_rootless(ctl, meta, endpoint):
    # Resolve the selected context once and use only its actual local Unix socket from here on.
    ctl.require(endpoint.startswith("unix:///"), "a local rootless Unix socket is required")
    sock = Path(endpoint.removeprefix("unix://")).resolve(strict=True)
    info = sock.stat()
    ctl.require(
        stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(),
        "rootless socket must belong to the operator",
    )
    os.environ.pop("DOCKER_CONTEXT", None)
    os.environ["DOCKER_HOST"] = "unix://" + str(sock)
    daemon = json.loads(ctl.docker("info", "--format", "{{json .}}"))
    ctl.require(
        daemon.get("ID") == meta["daemon"]
        and "name=rootless" in daemon.get("SecurityOptions", [])
        and daemon.get("OSType") == "linux"
        and int(daemon["ServerVersion"].split(".", 1)[0]) >= 28,
        "requires the existing pinned Linux rootless Engine 28+",
    )


def volume_bind(name, target):
    return f"type=volume,src={name},dst={target},volume-nocopy"


def file_bind(path, target):
    return f"type=bind,src={path},dst={target},readonly"


class Upgrade:
    def __init__(self, ctl, path, meta):
        self.ctl = ctl
        self.path = path
        self.project = meta["project"]
        self.meta = meta
        self.require = ctl.require
        self.docker = ctl.docker
        self.marker = path / MARKER
        self.old_spec = ctl.load(path / "api-spec.json")
        self.original = ctl.load(path / "api-config.json")
        self.require(
            ctl.load(path / "initialized.json") == {"project": self.project},
            "not an initialized standalone preview",
        )
        self.require(
            set(self.old_spec) == {"image", "port"}
            and image_id(self.old_spec["image"])
            and self.old_spec["port"] == PORT,
            "existing API must have a pinned local image and port 18286",
        )
        self.volumes = {side: f"{self.project}_interactions_{side}" for side in SIDES}
        accounts = self.original.get("accounts", [])
        self.require(
            set(self.original) == {"accounts"} and len(accounts) == 2,
            "expected the original two-account preview config (no interactions)",
        )
        self.subjects = {}
        self.account_tokens = set()
        for account in accounts:
            self.require(
                len(account.get("bindings", [])) == 1
                and account["bindings"][0]["role"] == "user"
                and account.get("public_origin") == ORIGIN
                and account.get("recording_intake_root") is None,
                "expected the synthetic loopback preview without recording spools",
            )
            side = next(
                (s for s in SIDES if account.get("storage_url") == f"http://storage-{s}:8000"), None
            )
            self.require(side is not None, "expected isolated preview Storage endpoints")
            binding = account["bindings"][0]
            self.require(side not in self.subjects, "preview Storage endpoints are aliased")
            self.subjects[side] = binding["subject"]
            self.account_tokens.update((binding["token"], binding["storage_token"]))
        self.require(
            len(set(self.subjects.values())) == 2 and len(self.account_tokens) == 4,
            "preview subjects or account credentials are aliased",
        )
        self.tokens = {}
        self.secret_dir = path / "interactions-worker-secrets"
        self.secret_files = {side: self.secret_dir / f"{side}.token" for side in SIDES}

    @property
    def active(self):
        return {
            **self.original,
            "interaction_catalog_directory": "/state/module-catalog",
            "interaction_roots": {
                self.subjects[side]: f"/state/interactions-{side}" for side in SIDES
            },
            "interaction_callers": [
                {"subject": self.subjects[side], "module_id": MODULE, "token": self.tokens[side]}
                for side in SIDES
            ],
        }

    def issue_credentials(self):
        used = self.account_tokens.copy()
        for side in SIDES:
            while (token := secrets.token_urlsafe(32)) in used:
                pass
            self.tokens[side] = token
            used.add(token)
        # Compose implements file-backed secrets as read-only binds. The isolated
        # worker UID needs read access, so 0444 files stay within the 0700 state tree.
        self.secret_dir.mkdir(mode=0o700)
        try:
            for side, path in self.secret_files.items():
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(self.tokens[side])
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o444)
                    os.fsync(stream.fileno())
        except Exception:
            self.remove_credentials()
            raise

    def remove_credentials(self):
        self.ctl.private_dir(self.secret_dir)
        for path in self.secret_files.values():
            path.unlink(missing_ok=True)
        self.secret_dir.rmdir()

    def receipt(self, image):
        return {
            "version": 2,
            "project": self.project,
            "original_spec": self.old_spec,
            "original_config_sha256": digest(self.original),
            "new_image": image,
            "worker_digests": {
                side: hashlib.sha256(self.tokens[side].encode("ascii")).hexdigest()
                for side in SIDES
            },
        }

    def staged_image(self):
        marker = self.ctl.load(self.marker)
        self.require(marker.get("version") == 2, "unexpected or legacy upgrade receipt")
        image = marker.get("new_image")
        self.ctl.private_dir(self.secret_dir)
        for side, path in self.secret_files.items():
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                self.require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid()
                    and info.st_nlink == 1
                    and stat.S_IMODE(info.st_mode) == 0o444
                    and info.st_size == 43,
                    "invalid private worker secret file",
                )
                token = stream.read(44).decode("ascii")
            self.require(TOKEN.fullmatch(token) is not None, "invalid private worker secret")
            self.tokens[side] = token
        self.require(
            len(set(self.tokens.values())) == 2
            and not self.account_tokens.intersection(self.tokens.values()),
            "aliased private worker credentials",
        )
        self.require(
            image_id(image) and marker == self.receipt(image),
            "upgrade receipt, worker credentials or original API config/spec changed",
        )
        return image

    def dc(self, *args, image=None):
        # Only the API/workers are targeted; they do not need PG or bootstrap secrets.
        return self.ctl.compose(
            self.meta,
            {},
            *args,
            api_spec=self.old_spec if image is None else {"image": image, "port": PORT},
            api_config=self.original if image is None else self.active,
            interaction_volumes=self.volumes if image is not None else None,
            interaction_secrets=self.secret_files if image is not None else None,
        )

    def container(self, service, *, optional=False):
        ids = self.docker(
            "ps",
            "-q",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--filter",
            "label=com.docker.compose.oneoff=False",
        ).splitlines()
        if optional and not ids:
            return None
        self.require(
            len(ids) == 1 and re.fullmatch(r"[0-9a-f]{64}", ids[0]),
            f"expected one running preview {service} container",
        )
        return json.loads(self.docker("container", "inspect", ids[0]))[0]

    def snapshot(self):
        identity = {}
        for service, image in (
            ("postgres", self.meta["pg"]),
            ("storage-a", self.meta["storage"]),
            ("storage-b", self.meta["storage"]),
        ):
            ctr = self.container(service)
            self.require(
                ctr["Image"] == image
                and ctr["State"]["Running"]
                and not self.docker("port", ctr["Id"]),
                f"unexpected preview {service} image, state, or host port",
            )
            if service == "postgres":
                self.require(
                    any(
                        m["Type"] == "volume"
                        and m["Name"] == self.project + "_postgres_data"
                        and m["Destination"] == "/var/lib/postgresql/data"
                        for m in ctr["Mounts"]
                    ),
                    "unexpected PostgreSQL volume",
                )
            identity[service] = (ctr["Id"], ctr["State"]["StartedAt"], ctr["RestartCount"])
        return identity

    def api(self, image, config):
        ctr = self.container("api")
        active = "interaction_callers" in config
        networks = {"account_a", "account_b", "edge"}
        if active:
            networks.update(f"worker_{side}" for side in SIDES)
        self.require(
            ctr["Image"] == image
            and ctr["State"]["Running"]
            and not ctr["HostConfig"].get("DeviceRequests")
            and not ctr["HostConfig"].get("Devices")
            and self.docker("port", ctr["Id"]) == f"8086/tcp -> 127.0.0.1:{PORT}",
            "unexpected API image or loopback port publication",
        )
        self.require(
            set(ctr["NetworkSettings"]["Networks"])
            == {f"{self.project}_{name}" for name in networks},
            "unexpected API networks",
        )
        mounts = {m["Destination"]: m for m in ctr["Mounts"]}
        # Environment-backed Compose secrets are copied into the container's
        # root filesystem by Compose; they do not show up in inspect Mounts.
        expected = set()
        if active:
            catalog = mounts.get("/state/module-catalog", {})
            self.require(
                catalog.get("Type") == "bind"
                and catalog.get("RW") is False
                and catalog.get("Source") == str(CATALOG),
                "API must use the read-only preview catalog",
            )
            expected.add("/state/module-catalog")
            for side in SIDES:
                dest = f"/state/interactions-{side}"
                expected.add(dest)
                queue = mounts.get(dest, {})
                self.require(
                    queue.get("Type") == "volume"
                    and queue.get("Name") == self.volumes[side]
                    and queue.get("RW") is True,
                    "unexpected API queue volume",
                )
        self.require(set(mounts) == expected, "unexpected API mounts")
        live = self.docker(
            "exec",
            ctr["Id"],
            "python",
            "-c",
            "import hashlib,json; from pathlib import Path; "
            "d=json.loads(Path('/run/secrets/api-config.json').read_bytes()); "
            "print(hashlib.sha256(json.dumps(d,sort_keys=True).encode()).hexdigest())",
        )
        self.require(live == digest(config), "running API config does not match private state")

    def volume(self, side):
        name = self.volumes[side]
        self.require(name != self.project + "_postgres_data", "refusing PostgreSQL volume")
        self.require(
            not self.docker("ps", "-aq", "--filter", f"volume={name}"),
            "a container still references a queue volume; owner initialization refused",
        )
        label = f"{self.project}/{side}"
        if name not in self.docker("volume", "ls", "--format", "{{.Name}}").splitlines():
            self.docker(
                "volume",
                "create",
                "--driver",
                "local",
                "--label",
                f"{LOCAL_VOLUME_LABEL}={label}",
                name,
            )
        volume = json.loads(self.docker("volume", "inspect", name))[0]
        self.require(
            volume["Driver"] == "local"
            and volume["Scope"] == "local"
            and not volume.get("Options")
            and volume["Labels"] == {LOCAL_VOLUME_LABEL: label},
            "interaction volume collision or non-local volume",
        )
        return volume_bind(name, "/data")

    def sandbox(self, image, *args, mounts=(), stdin=None, provision=False):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PREVIEW_", "COMPOSE_"))}
        cmd = [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--log-driver=none",
            "--memory=128m",
            "--cpus=0.5",
            "--pids-limit=32",
            "--entrypoint=python",
            "--user=" + ("0:0" if provision else "10001:10001"),
        ]
        if provision:
            cmd += ["--cap-add=CHOWN", "--cap-add=DAC_OVERRIDE", "--cap-add=FOWNER"]
        if stdin is not None:
            cmd += ["-i"]
        for mount in mounts:
            cmd += ["--mount", mount]
        self.ctl.run(
            [*cmd, image, *args],
            stdin=stdin,
            env=env,
            failure="candidate preflight or owner queue initialization failed",
        )

    def worker_network(self, side, *, optional=False):
        name = f"{self.project}_worker_{side}"
        if (
            optional
            and name not in self.docker("network", "ls", "--format", "{{.Name}}").splitlines()
        ):
            return None
        network = json.loads(self.docker("network", "inspect", name))[0]
        labels = network.get("Labels") or {}
        self.require(
            network["Name"] == name
            and network["Internal"]
            and network["Driver"] == "bridge"
            and network["Scope"] == "local"
            and not network["EnableIPv6"]
            and network["Options"].get("com.docker.network.bridge.gateway_mode_ipv4") == "isolated"
            and labels.get("com.docker.compose.project") == self.project
            and labels.get("com.docker.compose.network") == f"worker_{side}",
            "unexpected worker network identity or type",
        )
        return network

    def prepare(self, image):
        # Validate the candidate before any volume creation or SDK schema migration.
        self.sandbox(image, "-c", CHECK_FEATURES)
        for side in SIDES:
            network = self.worker_network(side, optional=True)
            self.require(not network or not network["Containers"], "worker network is not empty")
        self.dc("config", "--quiet", image=image)
        for side in SIDES:
            mounted = self.volume(side)
            self.sandbox(image, "-c", PROVISION, mounts=[mounted], provision=True)
        # This trusted, networkless one-shot runs as the API UID. Only it and the
        # preview API may ever open the SQLite/lock files. V1 initializes into V2 here.
        self.sandbox(
            image,
            "-c",
            INITIALIZE_OWNER,
            stdin=json.dumps(self.active),
            mounts=[
                file_bind(CATALOG, "/state/module-catalog"),
                *(volume_bind(self.volumes[s], f"/state/interactions-{s}") for s in SIDES),
            ],
        )

    def workers(self, image, *, fresh=False):
        api = self.container("api")
        for side, name in zip(SIDES, WORKERS, strict=True):
            ctr = self.container(name)
            host, cfg = ctr["HostConfig"], ctr["Config"]
            network = self.worker_network(side)
            self.require(
                ctr["Image"] == image
                and ctr["State"]["Running"]
                and (not fresh or ctr["RestartCount"] == 0)
                and not self.docker("port", ctr["Id"])
                and set(ctr["NetworkSettings"]["Networks"]) == {network["Name"]}
                and set(network["Containers"]) == {api["Id"], ctr["Id"]}
                and not host["Privileged"]
                and host["ReadonlyRootfs"]
                and host["CapDrop"] == ["ALL"]
                and not host["CapAdd"]
                and "no-new-privileges:true" in host["SecurityOpt"]
                and not host.get("DeviceRequests")
                and not host.get("Devices")
                and cfg["User"] == "10002:10002"
                and cfg["Entrypoint"] == ["python", "/demo/worker.py"]
                and not cfg["Cmd"]
                and not any(e.startswith("PREVIEW_") for e in cfg["Env"])
                and not any(t in e for t in self.tokens.values() for e in cfg["Env"]),
                "worker isolation configuration mismatch",
            )
            mounts = {m["Destination"]: m for m in ctr["Mounts"]}
            script = mounts.get("/demo/worker.py", {})
            secret = mounts.get(WORKER_SECRET, {})
            self.require(
                set(mounts) == {WORKER_SECRET, "/demo/worker.py"}
                and script.get("Type") == "bind"
                and script.get("RW") is False
                and script.get("Source") == str(PACKAGE / "worker.py")
                and secret.get("Type") == "bind"
                and secret.get("RW") is False
                and secret.get("Source") == str(self.secret_files[side]),
                "worker must mount only its read-only script and private Compose secret",
            )
            self.require(
                self.docker(
                    "exec",
                    ctr["Id"],
                    "python",
                    "-c",
                    "import hashlib, sys; sys.path.insert(0, '/demo'); "
                    "from worker import read_token; "
                    "print(hashlib.sha256(read_token().encode('ascii')).hexdigest())",
                )
                == hashlib.sha256(self.tokens[side].encode("ascii")).hexdigest(),
                "worker secret does not match its preview binding",
            )

    def probe(self, action):
        # Both configurations are read from stdin by the HTTP probe, never argv or console.

        result = self.ctl.run(
            [sys.executable, str(HERE / "interaction_probe.py"), action],
            stdin=json.dumps(
                [self.original, self.original if action == "baseline" else self.active]
            ),
            failure=f"preview HTTP {action} failed; inspect synthetic preview privately",
        )
        print(result)

    def upgrade(self, ref):
        self.require(not self.marker.exists(), "an upgrade is recorded; verify or roll back first")
        before = self.snapshot()
        self.api(self.old_spec["image"], self.original)
        self.require(
            all(self.container(name, optional=True) is None for name in WORKERS),
            "unexpected running preview worker",
        )
        self.ctl.image_pin(self.old_spec["image"])
        self.probe("baseline")
        image = self.ctl.image_pin(ref)
        self.require(image != self.old_spec["image"], "choose a new pinned API image")
        self.issue_credentials()
        try:
            self.prepare(image)
            self.ctl.save(self.marker, self.receipt(image))
        except Exception:
            if not self.marker.exists():
                self.remove_credentials()
            raise
        try:
            self.dc(
                "up",
                "-d",
                "--no-deps",
                "--force-recreate",
                "--wait",
                "--wait-timeout",
                "90",
                "api",
                image=image,
            )
            self.api(image, self.active)
            self.dc(
                "up", "-d", "--no-deps", "--wait", "--wait-timeout", "30", *WORKERS, image=image
            )
            self.workers(image, fresh=True)
            self.probe("jobs")
            self.workers(image, fresh=True)
            self.require(self.snapshot() == before, "preview PostgreSQL or Storage changed")
        except Exception:
            print("Upgrade failed after staging; attempting original API rollback", file=sys.stderr)
            self.rollback()
            raise
        print("Upgraded the synthetic preview API; two remote workers and synthetic jobs verified")

    def rollback(self):
        image = self.staged_image()
        before = self.snapshot()
        ctr = self.container("api", optional=True)
        self.require(
            ctr is None or ctr["Image"] in {image, self.old_spec["image"]},
            "an unrelated API replaced the preview API; refusing rollback",
        )
        self.ctl.image_pin(self.old_spec["image"])
        self.dc("rm", "--stop", "--force", *WORKERS, image=image)
        self.dc(
            "up", "-d", "--no-deps", "--force-recreate", "--wait", "--wait-timeout", "90", "api"
        )
        self.api(self.old_spec["image"], self.original)
        self.probe("baseline")
        for side in SIDES:
            network = self.worker_network(side, optional=True)
            if network is not None:
                self.require(not network["Containers"], "refusing to remove a populated network")
                self.docker("network", "rm", network["Id"])
        self.require(self.snapshot() == before, "preview PostgreSQL or Storage changed")
        self.marker.unlink()
        self.remove_credentials()
        print("Original pinned API restored; local interaction volumes retained")


def operate(ctl, path, meta, args, endpoint):
    pin_rootless(ctl, meta, endpoint)
    preview = Upgrade(ctl, path, meta)
    if args.action == "interactions-upgrade":
        preview.upgrade(args.api_image)
    elif args.action == "interactions-verify":
        image = preview.staged_image()
        preview.snapshot()
        preview.api(image, preview.active)
        preview.workers(image)
        preview.probe("jobs")
    elif args.action == "interactions-rollback":
        preview.rollback()
