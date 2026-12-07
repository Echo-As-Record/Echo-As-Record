"""Opt-in production-mode extension lifecycle: two real Storage DBs, real HTTP and SDK.

EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_MANAGED_EXTENSION_TESTS=1 uv run pytest -q
 tests/test_managed_extension_flow.py. Add EAR_WORKSPACE_BROWSER=1 for real Chromium.
Linux with unshare, mapped subordinate IDs, setpriv, Docker and cached postgres:17-alpine.
No remote URLs, host privileges, GPU, recognizer or paid model. Synthetic inputs only.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import runpy
import secrets
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
import psycopg
import pytest
import uvicorn
from ear_api.account_directory import AccountDirectory
from ear_api.managed_material_http import initialize_inbox
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec, new_id
from ear_storage import AuthOperator, StorageService, bootstrap, migrate
from ear_storage_client import Context, Create, PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError
from packaging.requirements import Requirement
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from modules.core.storage.tests.conftest import postgres_server as postgres_server
from modules.core.storage.tests.test_http_postgres import live_server

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/managed_extension_fixtures"
HOST = ROOT / "deploy/account-runtime"
sys.path.insert(0, str(HOST))
try:
    import managed_module_tick as mt

    build_scheduler = runpy.run_path(str(FIXTURES / "retained_scheduler.py"))["build"]
finally:
    sys.path.pop(0)

COL, PROC, APP = "survey_capture", "survey_decoder", "survey_view"
OWN = PROC + "_result"
IDS = (COL, PROC, APP)
SUBJECTS = ("cedar", "maple")
RESULT = f"/v1/module-results/{APP}"
CLAIM = "/v1/module-worker/claim"
CTRL = "/v1/settings/module-controls"
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(
        sys.platform != "linux" or os.getenv("EAR_RUN_MANAGED_EXTENSION_TESTS") != "1",
        reason="opt-in isolated Linux managed-extension flow",
    ),
]


def private(p):
    p.mkdir(mode=0o700)
    return p


def token():
    return secrets.token_urlsafe(32)


@contextmanager
def storage(pg, history_id, marker):
    # The inherited PG fixture starts a unique local Docker server; no arbitrary DSN.
    db = "ext_" + uuid.uuid4().hex
    with psycopg.connect(pg, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    dsn = make_conninfo(pg, dbname=db)
    try:
        migrate(dsn)
        bootstrap(
            dsn,
            DEFAULT_REGISTRY.extend(DataTypeSpec(OWN, "semantic", PROC)),
            additional_modules=[APP],
        )
        op = AuthOperator(dsn)
        reader = op.issue_principal("api", read_types=["activity", "artifact"])
        app_reader = op.issue_principal(APP, read_types=[OWN])
        writer = op.issue_principal(PROC, read_types=[OWN])
        with live_server(StorageService(dsn)) as origin:
            extractor = op.issue_principal("extraction")
            with RemoteStorageClient(extractor.token, origin, module="extraction") as client:
                client.write(
                    [Create("activity", history_id, {"title_md": marker})], Context.system()
                ).check()
            yield origin, reader.token, writer.token, app_reader.token
    finally:
        with psycopg.connect(pg, autocommit=True) as c:
            c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db)))


@contextmanager
def server(config, sock):
    origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
    # A fresh instance takes an install snapshot after each package deployment.
    app = create_multiuser_app(MultiuserSettings.model_validate(config))
    service = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None, lifespan="off"))
    listen = sock.dup()
    th = threading.Thread(target=service.run, kwargs={"sockets": [listen]}, daemon=True)
    th.start()
    try:
        until = time.monotonic() + 10
        while not service.started and time.monotonic() < until and th.is_alive():
            time.sleep(0.01)
        assert service.started
        with httpx.Client(base_url=origin, trust_env=False, timeout=10) as http:
            yield http
    finally:
        service.should_exit = True
        th.join(10)
        listen.close()
        assert not th.is_alive()


def auth(key):
    return {"Authorization": "Bearer " + key}


def call(http, key, method, path, status=200, **kw):
    headers = auth(key) | {"Origin": str(http.base_url).rstrip("/")} | kw.pop("headers", {})
    response = http.request(method, path, headers=headers, **kw)
    assert response.status_code == status, (method, path, response.status_code, status)
    return response.json()


def submit_point(catalog, http, key, x, y, expected=200):
    request = {"point": {"x": x, "y": y}, "origin": str(http.base_url).rstrip("/"), "token": key}
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(catalog / COL / "collect.py")],
        input=json.dumps(request),
        text=True,
        stdout=subprocess.PIPE,
        timeout=8,
        check=True,
    )
    reply = json.loads(result.stdout)
    assert reply["status"] == expected, (reply["status"], expected)
    return reply["response"]


def enable(http, key, scale):
    for name in IDS:
        call(
            http,
            key,
            "PUT",
            CTRL + "/" + name,
            json={
                "enabled": True,
                "values": {"scale": scale} if name == PROC else {},
                "expected_revision": 1,
            },
        )


def browser(http, key, score, root):
    if os.getenv("EAR_WORKSPACE_BROWSER") != "1":
        return
    choices = sorted(
        (Path.home() / ".cache/ms-playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"
        )
    )
    chrome = os.getenv("EAR_CHROME") or (str(choices[-1]) if choices else shutil.which("chromium"))
    assert chrome and shutil.which("node"), "opt-in browser prerequisites absent"
    subprocess.run(
        [
            "node",
            str(FIXTURES / "survey_browser.cjs"),
            chrome,
            str(private(root)),
            str(http.base_url).rstrip("/"),
            str(score),
        ],
        input=key,
        text=True,
        check=True,
        timeout=40,
    )


def stage_worker_dependencies(target: Path) -> None:
    """Copy installed wheel files; do not grant the worker access to the host venv.

    The host and uv cache can legitimately be 0700. Copy (never hardlink) the
    runtime closure so chmod below affects only this synthetic worker's files.
    No editable hooks, external paths, optional dev groups or arbitrary site files.
    """
    pending = [Requirement("ear-api"), Requirement("ear-module-sdk")]
    seen: set[tuple[str, frozenset[str]]] = set()
    copied: set[str] = set()
    while pending:
        req = pending.pop()
        dist = importlib.metadata.distribution(req.name)
        name = dist.metadata["Name"].lower().replace("_", "-")
        key = (name, frozenset(req.extras))
        if key in seen:
            continue
        seen.add(key)
        for text in dist.requires or []:
            dep = Requirement(text)
            if dep.marker is None or any(
                dep.marker.evaluate({"extra": extra}) for extra in {"", *req.extras}
            ):
                pending.append(dep)
        if name.startswith("ear-") or name in copied:
            continue  # First-party source is staged explicitly from the worktree.
        copied.add(name)
        assert dist.files
        for entry in dist.files:
            rel = Path(str(entry))
            if (
                rel.is_absolute()
                or ".." in rel.parts
                or "__pycache__" in rel.parts
                or rel.suffix in {".pth", ".pyc"}
                or rel.name in {"direct_url.json", "RECORD"}
            ):
                continue
            src = dist.locate_file(entry)
            assert isinstance(src, Path)  # No virtual archive paths or custom import hooks.
            assert src.is_file() and src.resolve(strict=True) == src
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)


@contextmanager
def worker(arena, inner, origin, subject, lane, worker_key, permit_key, catalog):
    # Only code and this worker's socket are exposed; in particular no mount of
    # either database, account inbox, browser bearer, admin or scheduler token.
    room = arena / subject
    room.mkdir(mode=0o750)
    for d in ("python", "deps", "lib"):
        (room / d).mkdir(mode=0o750)
    stage_worker_dependencies(room / "deps")
    for pkg in (
        "ear_module_sdk",
        "ear_contracts",
        "ear_contract_primitives",
        "ear_recording_contracts",
        "ear_location_contracts",
        "ear_librechat_contracts",
        "ear_api",
        "ear_materials",
        "ear_storage_client",
        "ear_llm_gateway",
        "ear_extraction",
        "ear_adapter",
        "ear_collect_legacy",
        "ear_recording_interface",
    ):
        spec = importlib.util.find_spec(pkg)
        assert spec and spec.origin
        shutil.copytree(
            Path(spec.origin).parent,
            room / "lib" / pkg,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    shutil.copyfile(HOST / "managed_module_tick.py", room / "lib/managed_module_tick.py")
    shutil.copyfile(catalog / PROC / "worker.py", room / "worker.py")
    room.chmod(0o750)
    for p in room.rglob("*"):
        p.chmod(0o750 if p.is_dir() else 0o440)
    sock_root = room / "sock"
    sock_root.mkdir(mode=0o770)
    sock_root.chmod(0o770)
    sock = sock_root / "run" / "tick"
    cmd = [
        "unshare",
        "--map-auto",
        "--map-root-user",
        "--mount",
        "--propagation",
        "private",
        "--",
        sys.executable,
        "-I",
        "-B",
        str(FIXTURES / "namespace_launch.py"),
        str(room),
        str(inner),
        str(os.geteuid()),
        str(catalog / PROC / "worker.py"),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={"PATH": os.defpath, "LANG": "C.UTF-8"},
    )
    try:
        assert proc.stdin and proc.stdout
        proc.stdin.write(
            json.dumps(
                {
                    "origin": origin,
                    "subject": subject,
                    "socket": str(sock),
                    "worker_token": worker_key,
                    "storage_url": lane[0],
                    "storage_token": lane[2],
                }
            )
            + "\n"
        )
        proc.stdin.close()
        assert (
            select.select([proc.stdout], [], [], 15)[0]
            and proc.stdout.readline().strip() == "ready"
        ), "isolated worker failed to start"
        uid = sock.stat().st_uid
        assert uid not in (0, os.geteuid())
        yield mt.Binding(
            subject=subject,
            module_id=PROC,
            socket_path=sock,
            worker_uid=uid,
            permit_token=SecretStr(permit_key),
        )
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(10)
        if proc.stdout:
            proc.stdout.close()


def test_managed_extension_cross_module_flow(postgres_server, tmp_path):
    assert os.getuid() != 0, "run as normal user with existing subordinate UID/GID ranges"
    assert all(shutil.which(x) for x in ("newuidmap", "newgidmap", "unshare", "mount", "setpriv"))
    tmp_path = tmp_path.resolve()
    catalog = private(tmp_path / "installed")
    materials = private(tmp_path / "materials")
    controls = private(tmp_path / "controls")
    owner = private(tmp_path / "scheduler")
    for name in IDS:
        shutil.copytree(FIXTURES / name, catalog / name)
    bindings = {
        "version": 1,
        "routes": [
            {
                "source": COL,
                "kind": "survey_fix",
                "versions": [1],
                "target": PROC,
                "max_bytes": 4096,
            }
        ],
        "results": {APP: {"producer": PROC, "type": OWN}},
    }
    route = materials / "bindings.json"
    route.write_text(json.dumps(bindings))
    route.chmod(0o600)
    directory_path = private(tmp_path / "directory") / "accounts.json"
    directory = AccountDirectory(directory_path)
    admin = directory.bootstrap(subject="operator").credential
    users = []
    worker_keys = []
    permits = []
    for s in SUBJECTS:
        cred = directory.create(admin, subject=s).credential
        users.append(cred.get_secret_value())
        worker_keys.append(token())
        permits.append(token())
        private(private(materials / s) / "inbox")
        initialize_inbox(materials, s)
    mt.init_ledger(owner)
    with ExitStack() as st:
        history_id = new_id()
        history_path = f"/v1/records/activity/{history_id}"
        lanes = [st.enter_context(storage(postgres_server, history_id, s)) for s in SUBJECTS]
        sock = st.enter_context(socket.socket())
        sock.bind(("127.0.0.1", 0))
        sock.listen(32)
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cfg = {
            "mode": "production",
            "account_directory_file": directory_path,
            "account_module_settings_directory": controls,
            "managed_modules_directory": catalog,
            "managed_module_grants": list(IDS),
            "managed_materials_directory": materials,
            "managed_module_workers": [],
            "accounts": [],
        }
        for i, s in enumerate(SUBJECTS):
            lane = lanes[i]
            result_readers = materials / s / "result-readers.json"
            result_readers.write_text(json.dumps({"version": 1, "readers": {APP: lane[3]}}))
            result_readers.chmod(0o600)
            cfg["accounts"].append(
                {
                    "storage_url": lane[0],
                    "public_origin": origin,
                    "bindings": [
                        {"subject": s, "role": "user", "token": token(), "storage_token": lane[1]}
                    ],
                }
            )
            cfg["managed_module_workers"].extend(
                [
                    {
                        "subject": s,
                        "module_id": PROC,
                        "token": worker_keys[i],
                        "permit_only": False,
                    },
                    {"subject": s, "module_id": PROC, "token": permits[i], "permit_only": True},
                ]
            )
            assert directory.request_initialization(SecretStr(users[i])) == "pending"
            with (
                RemoteStorageClient(lane[3], lane[0], module=APP) as projection,
                pytest.raises(PermissionDenied),
            ):
                projection.query(Query("activity"))
            # Operator-side fixture completes ONLY after the real DB/identity is live.
            with RemoteStorageClient(lane[1], lane[0], module="api") as stock_api:
                with pytest.raises(PermissionDenied):
                    stock_api.query(Query(OWN))
                directory.finish_initialization(s, ready=True)
        with pytest.raises(AuthenticationError):
            RemoteStorageClient(lanes[1][2], lanes[0][0], module=PROC)
        # Each worker is on a distinct subordinate UID. Socket path needs a short,
        # traversable private-code arena, not pytest's 0700 credential directory.
        arena = Path(
            st.enter_context(tempfile.TemporaryDirectory(prefix="ear-ext-", dir="/var/tmp"))
        )
        arena.chmod(0o750)
        procbindings = [
            st.enter_context(
                worker(arena, i + 1, origin, s, lanes[i], worker_keys[i], permits[i], catalog)
            )
            for i, s in enumerate(SUBJECTS)
        ]
        assert len({b.worker_uid for b in procbindings}) == 2

        once = build_scheduler(owner, cfg, procbindings)

        def tick(i):
            return once()[SUBJECTS[i]][PROC]["tick"]

        a, b = users
        with server(cfg, sock) as http:
            enable(http, a, 7)
            submit_point(catalog, http, b, 8, 3, 403)
            assert tick(1) == "not_admitted"
            receipt = submit_point(catalog, http, a, 4, 3)
            assert receipt["state"] == "accepted" and not receipt["duplicate"]
            assert submit_point(catalog, http, a, 4, 3)["duplicate"]
            for client_key in (a, worker_keys[0], permits[0]):
                r = http.post(CLAIM, headers=auth(client_key), json={})
                assert r.status_code in {401, 403, 404, 422}
            assert call(http, a, "GET", RESULT)["items"] == []
            assert tick(0) == "done" and tick(0) == "idle"
            (item_a,) = call(http, a, "GET", RESULT)["items"]
            assert item_a["payload"] == {"score": 31, "receipt": receipt["id"]}
            assert uuid.UUID(item_a["id"]).version == 7
            browser(http, a, 31, tmp_path / "browser-a")
            enable(http, b, 3)
            assert (
                call(http, b, "GET", RESULT)["items"] == []
            )  # Even with permission B cannot see A.
            # Account-level transition via the API; no uninstall or global config change.
            call(http, a, "PUT", CTRL + "/" + PROC, json={"enabled": False, "expected_revision": 2})
            assert (
                tick(0) == "not_admitted"
                and call(http, a, "GET", RESULT, 409)["code"] == "module_dependency_unavailable"
            )
            other = submit_point(catalog, http, b, 8, 3)
            assert other["id"] != receipt["id"]
            assert tick(1) == "done" and tick(1) == "idle"
            (item_b,) = call(http, b, "GET", RESULT)["items"]
            assert item_b["payload"] == {"score": 27, "receipt": other["id"]}
            assert item_b["id"] != item_a["id"]
            call(
                http,
                a,
                "PUT",
                CTRL + "/" + PROC,
                json={"enabled": True, "expected_revision": 3, "values": {"scale": 7}},
            )
            assert call(http, a, "GET", RESULT)["items"] == [item_a]
            browser(http, b, 27, tmp_path / "browser-b")
            stock = call(http, a, "GET", "/v1/session")
        # Simulate package withdrawal/reinstall and a controlled API restart,
        # leaving the operator bindings and both users' data intact. A stale
        # collector process on a client device must not bypass package removal.
        parking = private(tmp_path / "withdrawn")
        for removed in (PROC, COL, APP):
            original = (catalog / removed).resolve(strict=True)
            parked = parking / removed
            assert original.parent == catalog and original.name in IDS and not parked.exists()
            original.rename(parked)
            try:
                with server(cfg, sock) as http:
                    views = {m["id"] for m in call(http, a, "GET", "/v1/web-views")["modules"]}
                    assert removed not in views
                    for key, marker in zip(users, SUBJECTS, strict=True):
                        assert call(http, key, "GET", history_path)["payload"]["title_md"] == marker
                    if removed == PROC:
                        details = call(http, a, "GET", CTRL + "/" + APP)
                        assert details["readiness"] == "dependency_unavailable"
                        assert details["unavailable_dependencies"] == [PROC]
                        assert (
                            call(http, a, "GET", RESULT, 409)["code"]
                            == "module_dependency_unavailable"
                        )
                        assert tick(0) == tick(1) == "not_admitted"
                        assert (
                            submit_point(catalog, http, a, 4, 3, 409)["code"]
                            == "module_dependency_unavailable"
                        )
                    elif removed == COL:
                        assert (
                            submit_point(parking, http, a, 4, 3, 409)["code"]
                            == "module_dependency_unavailable"
                        )
                        assert call(http, b, "GET", RESULT)["items"] == [item_b]
                        assert tick(1) == "idle"
                    else:
                        assert (
                            http.get(
                                "/results/module-assets/survey_view/survey.js", headers=auth(a)
                            ).status_code
                            == 404
                        )
                        assert (
                            submit_point(catalog, http, a, 4, 3)["duplicate"] and tick(0) == "idle"
                        )
                    assert call(http, a, "GET", "/v1/session") == stock
            finally:
                assert parked.resolve(strict=True).parent == parking and not original.exists()
                parked.rename(original)
            with server(cfg, sock) as http:
                views = [m["id"] for m in call(http, a, "GET", "/v1/web-views")["modules"]]
                assert views.count(APP) == 1
                assert call(http, a, "GET", RESULT)["items"] == [item_a]
                assert call(http, b, "GET", RESULT)["items"] == [item_b]
                assert tick(0) == tick(1) == "idle"
                assert submit_point(catalog, http, a, 4, 3)["duplicate"]
