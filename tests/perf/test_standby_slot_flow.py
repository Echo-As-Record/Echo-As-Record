"""Two-stage isolated acceptance, not a timing claim for a resident mapped scheduler.

EAR_RUN_STANDBY_SLOT_E2E=1 EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 \
EAR_WORKSPACE_BROWSER=1 .venv/bin/python -m pytest -qs tests/perf/test_standby_slot_flow.py

Host phase: unmodified local Runtime prepares and live-verifies stock DB/JetStream/
Storage + ACL/peer-UID UDS/Gateway. API phase: after this one-shot owner exits, we
hand only these disposable, same-inode API resources to a private mapped UID. No
second directory, rebinding DTO, direct ready/claim call, route mock or writable
socket bind. The local supervisor is NOT the deployed mapped runtime. Offline only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from modules.core.storage.tests import test_managed_account_flow as flow
from modules.core.storage.tests.conftest import postgres_server as postgres_server

pytestmark = [pytest.mark.postgres, pytest.mark.nats]

# All mounts occur AFTER entering a new unprivileged user/mount/PID namespace;
# no added container capability or privilege in the initial namespace. Only public
# code, our ephemeral API views, /dev/null, /dev/urandom and its own proc are bound.
_SUPERVISE = r"""
import ctypes,os,sys,subprocess,socket,signal
from pathlib import Path
base,uid,fd,port,repo,prefix = sys.argv[1:]
base,jail,repo,uid=Path(base),Path(base)/'jail',Path(repo),int(uid)
sys.path.insert(0,str(repo/'deploy/account-runtime'))
roots=['identity','published','policy','api-resources']
def handoff(n):
    for name in roots:
        root=base/name
        assert root.parent==base and root.is_dir() and not root.is_symlink()
        def change(node):
            assert node.is_relative_to(base) and not node.is_symlink()
            if not n: os.chown(node,n,n,follow_symlinks=False)
            if node.is_dir():
                for item in node.iterdir(): change(item)
            if n: os.chown(node,n,n,follow_symlinks=False)
        change(root)
def mount(*argv):
    subprocess.run(['/usr/bin/mount',*map(str,argv)],check=True,stdout=subprocess.DEVNULL)
def bind(src,dst,ro=True):
    src,dst=Path(src),jail/str(dst).lstrip('/')
    if src.is_dir(): dst.mkdir(parents=True,exist_ok=True)
    else:
        dst.parent.mkdir(parents=True,exist_ok=True); dst.touch()
    mount('--bind',src,dst)
    if ro: mount('-o','remount,bind,ro,nosuid,nodev',dst)
jail.mkdir(mode=0o755)
try:
    handoff(uid)
    for name in roots:
        bind(base/name,base/('resources' if name=='api-resources' else name),False)
    bind(base/'s',base/'s')
    # Bind only workspace Python packages and the interpreter, not home, .git,
    # .env, host state, Docker socket or other UIDs' directories.
    for path in [repo/'.venv',repo/'libs',repo/'modules',repo/'pyproject.toml',Path(prefix)]:
        bind(path,path)
    for p in ['/usr/lib','/dev/null','/dev/urandom']:
        if Path(p).exists(): bind(p,p)
    for n in ('lib','lib64'):
        (jail/n).symlink_to('/usr/lib')
    (jail/'proc').mkdir(); mount('-t','proc','-o','ro,nosuid,nodev,noexec','proc',jail/'proc')
    (jail/'tmp').mkdir(); mount('-t','tmpfs','-o','mode=1777,nosuid,nodev','tmpfs',jail/'tmp')
    child=os.fork()
    if child==0:
        try:
            os.chroot(jail); os.chdir('/'); os.setgroups([]); os.setgid(uid); os.setuid(uid)
            assert os.getresuid()==(uid,)*3 and not os.getgroups()
            assert ctypes.CDLL(None).prctl(38,1,0,0,0) == 0  # PR_SET_NO_NEW_PRIVS
            fields=dict(x.split(':',1) for x in Path('/proc/self/status').read_text().splitlines())
            assert int(fields['CapEff'],16)==0 and fields['NoNewPrivs'].strip()=='1'
            from ear_api.multiuser import MultiuserSettings,create_multiuser_app
            import uvicorn
            cfg={'mode':'production','managed_accounts_only':True,'accounts':[],
                 'server':{'public_origin':'http://127.0.0.1:'+port},
                 'account_directory_file':base/'identity/accounts.json',
                 'account_module_settings_directory':base/'policy',
                 'managed_runtime_directory':base/'published',
                 'managed_runtime_resources_directory':base/'resources',
                 'managed_storage_socket_directory':base/'s',
                 'approved_model_base_urls':['https://model.c32.invalid/v1']}
            server=uvicorn.Server(uvicorn.Config(create_multiuser_app(MultiuserSettings.model_validate(cfg)),
                access_log=False,log_config=None,log_level='critical',lifespan='off',ws='none'))
            server.run(sockets=[socket.socket(fileno=int(fd))]); os._exit(0)
        except BaseException as e:
            import traceback
            frames=[(Path(x.filename).name,x.lineno) for x in traceback.extract_tb(e.__traceback__)]
            print('isolated API error',type(e).__name__,frames,file=sys.stderr,flush=True)
            os._exit(1)
    os.close(int(fd)); sys.stdin.buffer.read(1)
    try: os.kill(child,signal.SIGTERM)
    except ProcessLookupError: pass
    assert os.waitstatus_to_exitcode(os.waitpid(child,0)[1]) in (0,-signal.SIGTERM)
finally:
    handoff(0)
"""


class _Services:
    """Same stock combined service as LocalLaneBackend; return listener owner PID."""

    def __init__(self, stack):
        self.children = {}
        self.stack = stack

    def __call__(self, lane):
        key = lane.plan.subject
        if key not in self.children:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                    'runpy.run_path(sys.argv.pop(1),run_name="__main__")',
                    str(flow.DEPLOY),
                    str(flow.DEPLOY / "provision_lane.py"),
                    str(lane.root),
                ],
                env={},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.stack.callback(flow._stop, proc)
            self.children[key] = proc
        child = self.children[key]
        assert child.poll() is None
        return child.pid


def init_any(browser):
    # The existing Browser helper returns only credentials/receipts for old actions.
    child = browser.child
    assert child.stdin is not None
    child.stdin.write(b'{"action":"initialize_any"}\n')
    child.stdin.flush()
    reply = json.loads(flow._line(child, "Chromium initialize_any", timeout=35))
    assert reply.get("ok") is True and reply.get("initStatus") in (200, 202)
    return reply["initStatus"]


@pytest.mark.parametrize("external", [False, True], ids=["loopback-browser", "external-origin-api"])
def test_isolated_preparation_and_mapped_api(request, monkeypatch, external):
    if os.getenv("EAR_RUN_STANDBY_SLOT_E2E") != "1":
        pytest.skip("requires disposable local PostgreSQL, JetStream, Chromium and mapped UID")
    for k in ("EAR_RUN_POSTGRES_TESTS", "EAR_RUN_NATS_TESTS", "EAR_WORKSPACE_BROWSER"):
        assert os.getenv(k) == "1", "explicit integration gates required"
    assert not any(
        os.getenv(k)
        for k in ("EAR_POSTGRES_TEST_DSN", "EAR_NATS_TEST_DSN", "DOCKER_HOST", "DOCKER_CONTEXT")
    )
    assert os.getuid() != 0
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.syspath_prepend(str(flow.DEPLOY))
    from managed_runtime import Runtime
    from provision_lane_socket import _peer_acl

    options = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    options.pop("connect_timeout")
    dsn = SecretStr(make_conninfo("", **options))
    image = flow.local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0
    node = shutil.which("node")
    assert node
    candidates = sorted(
        (Path.home() / ".cache/ms-playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
        )
    )
    chrome = Path(
        os.getenv("EAR_CHROME")
        or (str(candidates[-1]) if candidates else shutil.which("chromium") or "")
    )
    assert chrome.is_absolute() and os.access(chrome, os.X_OK)
    uid = int(os.environ.get("EAR_LANE_SOCKET_TEST_SUBUID", "110000"))
    gid = int(os.environ.get("EAR_LANE_SOCKET_TEST_SUBGID", str(uid)))
    with (
        tempfile.TemporaryDirectory(prefix="ear-slot-", dir="/var/tmp") as work,
        ExitStack() as stack,
    ):
        base = Path(work)
        base.chmod(0o711)
        identity = flow._dir(base / "identity") / "accounts.json"
        directory = flow.AccountDirectory(identity)
        owner = directory.bootstrap(subject="alpha").credential
        registry, resources, policy, slot, shared, apires = [
            flow._dir(base / n)
            for n in ("published", "resources", "policy", "slot", "s", "api-resources")
        ]
        os.setxattr(shared, "system.posix_acl_access", _peer_acl(7, uid, 1))
        stack.callback(flow._remove_brokers, resources)
        listener = stack.enter_context(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        port = listener.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        inventory = flow.provision.HostInventory(
            account_directory_file=identity,
            managed_runtime_directory=registry,
            managed_runtime_resources_directory=resources,
            policy_root=policy,
            public_origin=origin,
            postgres_admin_dsn=dsn,
            nats_image=image.stdout.strip(),
            approved_model_base_urls=("https://model.c32.invalid/v1",),
            storage_socket_root=shared,
            api_host_uid=uid,
            recording=flow.provision.Recording(
                adapter_version="ear-native/0.1.0+c32-fixture",
                launcher_argv=("/usr/bin/false",),
                ffmpeg_path="/usr/bin/false",
                ffprobe_path="/usr/bin/false",
            ),
        )
        services = _Services(stack)
        backend = flow.local.LocalLaneBackend(inventory, services=services)
        assert directory.request_initialization(owner) == "pending"
        flow._reconcile(inventory, directory, services, {"alpha": "ready"})
        flow.managed_dispatch.initialize_slot(inventory, slot)
        runtime = Runtime(
            flow.provision.HostConfig(enabled=True, inventory=inventory, standby_slot=True),
            slot,
            backend=backend,
        )
        start = time.monotonic()
        report = runtime.run(serve=False, stop=threading.Event(), report=lambda _: None)
        assert report.provisioning.get("__standby__") == "offered", report.provisioning
        print("EAR_ISOLATED_HOST_PREPARE_MS", round(1000 * (time.monotonic() - start), 1))
        record = directory.standby_slot()
        assert record is not None and record[1] == "prepared"
        physical = record[0]
        assert physical.startswith("earslot_")
        assert {a.subject for a in directory.list_accounts(owner)} == {"alpha"}
        assert set(services.children) == {"alpha", physical}
        old = flow._lane(resources, "alpha")
        warm = flow._lane(resources, physical)
        assert old.plan.name != warm.plan.name and old.plan.nats_port != warm.plan.nats_port
        assert len({p.plan.storage_port for p in (old, warm)}) == 2
        assert (
            flow._required_document(old.root / "broker.json")["container_id"]
            != flow._required_document(warm.root / "broker.json")["container_id"]
        )
        before = {
            p.plan.subject: hashlib.sha256(
                (registry / (p.plan.subject + ".json")).read_bytes()
            ).digest()
            for p in (old, warm)
        }
        # The local (non-mapped) provisioner owns a combined control + API tree.
        # Give ONLY the existing API inodes to the separate UID, never host credentials.
        for p in (old, warm):
            target = flow._dir(apires / p.plan.subject)
            for name in ("spool", "model-profile"):
                src, dst = p.root / name, target / name
                assert (
                    src.resolve() == resources / p.plan.subject / name
                    and dst.resolve() == apires / p.plan.subject / name
                )
                assert src.is_dir() and not dst.exists()
                src.rename(dst)
        public_host = "ear.example.test"
        public_origin = "https://" + public_host
        origin_headers = {"Host": public_host, "Origin": public_origin} if external else {}
        api_env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
        if external:
            # Model the HTTP leg *after* trusted TLS termination. All actual network
            # connections stay in this local, disposable test. No public DNS or PKI.
            api_env["EAR_API_EXTERNAL_HTTPS_ORIGIN"] = public_origin
        api = subprocess.Popen(
            [
                "/usr/bin/unshare",
                "--map-root-user",
                f"--map-users=10001:{uid}:1",
                f"--map-groups=10001:{gid}:1",
                "--mount",
                "--pid",
                "--fork",
                "--propagation",
                "private",
                sys.executable,
                "-I",
                "-B",
                "-c",
                _SUPERVISE,
                str(base),
                "10001",
                str(listener.fileno()),
                str(port),
                str(flow.REPO),
                sys.base_prefix,
            ],
            pass_fds=(listener.fileno(),),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            env=api_env,
        )

        def stop_api():
            assert api.stdin is not None
            api.stdin.close()
            assert api.wait(timeout=20) == 0

        stack.callback(stop_api)
        http = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=5))

        def reachable():
            assert api.poll() is None
            try:
                return http.get("/v1/session", timeout=0.5).status_code == 200
            except httpx.HTTPError:
                return False

        flow._until("isolated live API", reachable, timeout=20)
        browser = flow.Browser(stack, base, origin, node, chrome)
        owner_key = owner.get_secret_value()
        key = browser("create", token=owner_key, subject="charlie", peers=["alpha"])
        assert key
        browser("uninitialized", token=key, subject="charlie")
        assert (
            flow._call(http, key, "GET", "/v1/session", 503)["code"] == "personal_lane_unavailable"
        )
        if external:
            assert http.get(flow.ACCOUNTS, headers=origin_headers).status_code == 401
            assert http.get("/v1/module-worker/permit", headers=origin_headers).status_code == 404
            # Mismatched origins must not consume the pre-warmed slot.
            rejected = flow._call(
                http, key, "POST", flow.ACCOUNT_RUNTIME, 403, headers={"Host": public_host}, json={}
            )
            assert rejected["code"] == "cross_origin_denied"
            assert flow._call(http, key, "GET", flow.ACCOUNT_RUNTIME) == {"state": "uninitialized"}
        tick = time.monotonic()
        if external:
            activated = flow._call(
                http, key, "POST", flow.ACCOUNT_RUNTIME, headers=origin_headers, json={}
            )
            assert activated == {"state": "ready"}
        else:
            assert init_any(browser) == 200, "pre-verified slot not claimed"
            browser("ready", subject="charlie")
        assert flow._call(http, key, "GET", flow.ACCOUNT_RUNTIME, headers=origin_headers) == {
            "state": "ready"
        }
        assert flow._call(http, key, "GET", flow.ME) == {"role": "user", "subject": "charlie"}
        ctrl = f"{flow.CONTROLS}/{flow.NOTES}"
        enable = {"enabled": True, "expected_revision": 1}
        initial = flow._call(http, owner_key, "GET", ctrl)
        assert not initial["effective_enabled"]
        flow._call(http, key, "PUT", ctrl, json=enable)
        assert flow._call(http, owner_key, "GET", ctrl) == initial
        reply = flow._call(
            http,
            key,
            "POST",
            "/v1/feedback",
            202,
            headers=origin_headers,
            json={
                "request_id": flow.new_id(),
                "module": "extraction",
                "command": {"kind": "extract", "interval": flow.INTERVAL},
            },
        )
        feedback = f"/v1/feedback/{reply['feedback_id']}/status"
        assert flow._call(http, key, "GET", feedback, headers=origin_headers)["status"] == "pending"
        print(
            "EAR_ISOLATED_EXTERNAL_API_MS" if external else "EAR_ISOLATED_MAPPED_API_CLICK_MS",
            round(1000 * (time.monotonic() - tick), 1),
            "initial_http",
            200,
        )
        flow._call(http, owner_key, "PUT", ctrl, json=enable)
        assert (
            flow._call(http, owner_key, "GET", feedback, 404, headers=origin_headers)["code"]
            == "not_found"
        )
        # This writes a real intake receipt, but intentionally does not start ASR.
        recording = f"{flow.CONTROLS}/{flow.RECORDING}"
        flow._call(http, key, "PUT", recording, json=enable)
        assert flow._call(http, owner_key, "GET", recording)["effective_enabled"] is False
        upload = flow._call(
            http,
            key,
            "POST",
            flow.UPLOAD,
            202,
            headers={"Content-Type": "audio/wav", "X-Recording-Started-At": flow.START},
            content=flow._wav(303),
        )
        receipt = f"{flow.UPLOAD}/{upload['id']}"
        assert flow._call(http, key, "GET", receipt)["state"] == "queued"
        flow._call(http, owner_key, "PUT", recording, json=enable)
        assert flow._call(http, owner_key, "GET", receipt, 404)["code"] == "not_found"
        assert flow._call(http, key, "POST", flow.ACCOUNT_RUNTIME, json={}) == {"state": "ready"}
        assert (
            flow._call(http, owner_key, "POST", flow.ACCOUNTS, 409, json={"subject": physical})[
                "code"
            ]
            == "account_subject_reserved"
        )
        accounts = flow._call(http, owner_key, "GET", flow.ACCOUNTS)["accounts"]
        assert {a["subject"] for a in accounts} == {"alpha", "charlie"}
        rev = next(a["revision"] for a in accounts if a["subject"] == "charlie")
        assert (
            flow._call(
                http,
                owner_key,
                "POST",
                f"{flow.ACCOUNTS}/charlie/disable",
                json={"expected_revision": rev},
            )["state"]
            == "disabled"
        )
        assert flow._call(http, key, "GET", feedback, 401)["code"] == "unauthenticated"
        nxt = flow._call(http, owner_key, "POST", flow.ACCOUNTS, 201, json={"subject": "delta"})[
            "credential"
        ]
        assert flow._call(http, nxt, "POST", flow.ACCOUNT_RUNTIME, 202, json={}) == {
            "state": "pending"
        }
        assert (
            flow._call(http, nxt, "GET", "/v1/session", 503)["code"] == "personal_lane_unavailable"
        )
        # Once the API stops, its namespace supervisor restores fixture ownership.
        http.close()
        stop_api()
        assert directory.physical_subject("charlie") == physical
        assert directory.physical_subject("alpha") == "alpha"
        assert directory.standby_slot() is None
        assert before == {
            s: hashlib.sha256((registry / (s + ".json")).read_bytes()).digest() for s in before
        }
