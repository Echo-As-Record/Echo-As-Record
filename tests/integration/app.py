"""真实 Tenon、回环 HTTP、受控合成应用与临时服务变体。所有数据和运行目录均为临时合成。"""

import argparse
import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid7

import httpx2

from src.ear_core.modules.models import Object
from tests.integration.server import postgres
from tests.integration.tenon import API, CORE, Console, running
from tests.support import new_test_database
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer
from tests.test_raw_api import SAMPLE, capture

PROBE = Path(__file__).resolve().parents[1] / "fixtures/app"
MODULES = API + "/modules"
CALLS = API + "/app-calls"
GRANTS = API + "/users/me/module-grants"


def account(client: httpx2.Client, name: str) -> None:
    client.post(REGISTER, json=ACCOUNT | {"username": name}).raise_for_status()
    result = (
        client.post(LOGIN, json=CREDENTIALS | {"username": name})
        .raise_for_status()
        .json()
    )
    client.headers.update(bearer(result["access_token"]))


def module_path(entry: Object) -> str:
    return f"{MODULES}/{entry['id']}"


def access(
    client: httpx2.Client, entry: Object, enabled: bool, grants: list[str]
) -> Object:
    return (
        client.put(
            f"{GRANTS}/{entry['id']}",
            json={
                "enabled": enabled,
                "base_policy_revision": entry["policy_revision"],
                "granted_permissions": grants,
                "granted_scope_ids": [],
            },
        )
        .raise_for_status()
        .json()
    )


def page_for(client: httpx2.Client, entry: Object) -> Object:
    return (
        client.get(f"{module_path(entry)}/resources/{entry['app_revision']}/default")
        .raise_for_status()
        .json()
    )


def envelope(entry: Object, page: Object, slot: str, values: Object) -> Object:
    call = page["calls"][slot]
    args = {key: values[path] for key, path in call["arguments"].items()}
    if slot not in ("load", "index"):
        args["request_id"] = str(uuid7())
    return {
        "app_id": entry["id"],
        "app_revision": entry["app_revision"],
        **call,
        "arguments": args,
    }


def post(client: httpx2.Client, request: Object, expected: int = 200) -> Object:
    response = client.post(CALLS, json=request)
    assert response.status_code == expected, (
        response.status_code,
        expected,
        response.json().get("type"),
    )
    return response.json()


def exercise(
    client: httpx2.Client, other: httpx2.Client, entry: Object, host: Console
) -> tuple[Object, Object]:
    path = module_path(entry)
    assert not entry["enabled"] and entry["granted_scopes"] == []
    assert re.fullmatch("[0-9a-f]{64}", entry["app_revision"])
    assert "availability" not in entry and "granted_scope_ids" not in entry
    assert (
        client.get(f"{path}/resources/{entry['app_revision']}/default").status_code
        == 403
    )
    initial = entry
    entry = access(client, entry, True, [])
    assert (
        client.put(
            f"{GRANTS}/{entry['id']}",
            json={
                "enabled": False,
                "base_policy_revision": initial["policy_revision"],
                "granted_permissions": [],
            },
        ).status_code
        == 409
    )
    page = page_for(client, entry)
    view = {"view.date": "2026-12-17", "view.timezone": "UTC"}
    load = envelope(entry, page, "load", view)
    empty = {"provider": entry["id"], "marker": None, "pending": False}
    assert post(client, load) == empty
    assert post(other, load, 403)["type"].endswith("/module-disabled")
    second = online(other, entry["id"])
    access(other, second, True, ["records.read"])
    write = envelope(
        entry,
        page,
        "save",
        view
        | {
            "draft.id": str(uuid7()),
            "draft.base_revision": None,
            "draft.list": [{"id": str(uuid7()), "value": "合成"}],
        },
    )
    post(client, write | {"arguments": {}}, 422)
    post(client, write | {"arguments": {"request_id": "bad"}}, 422)
    post(client, load | {"arguments": {"request_id": str(uuid7())}}, 422)
    assert post(client, write) == {"echo": write["arguments"]}
    expected = empty | {"marker": write["arguments"]["request_id"]}
    assert post(client, load) == expected and post(other, load) == empty
    assert post(client, load | {"method": "internal_only"}, 404)["type"].endswith(
        "/method-not-exported"
    )
    post(client, load | {"app_revision": str(uuid7())}, 422)
    post(client, load | {"app_revision": "0" * 64}, 409)
    post(client, load | {"arguments": {"user_id": 1}}, 422)

    def command(name: str) -> Object:
        return load | {"arguments": {"command": name}}

    assert post(client, command("conflict"), 409)["type"].endswith("/revision-conflict")
    assert post(client, command("leak"), 502)["type"].endswith("/invalid-app-result")
    scan = envelope(
        entry,
        page,
        "index",
        {"view.start_date": view["view.date"], "view.end_date": "2026-12-18"},
    )
    denied = post(client, scan, 403)["permission_request"]
    assert denied["missing_permissions"] == ["records.read"]
    assert (
        denied["app_id"] == entry["id"]
        and "installation_id" not in denied
        and denied["method"] == scan["method"]
    )
    entry = access(client, entry, True, denied["missing_permissions"])
    (row,) = client.get(API + "/records").raise_for_status().json()["items"]
    assert post(client, scan) == {"ids": [row["id"]]}
    assert post(other, scan) == {"ids": []}

    def begin() -> None:
        request = envelope(
            entry, page, "generate", view | {"data.id": None, "data.revision": None}
        )
        assert post(client, request, 202) == {
            "task_id": request["arguments"]["request_id"]
        }
        assert post(client, load) == expected | {"pending": True}
        assert post(other, load) == empty

    # 第二次 HTTP 调用只触发探针继续，读取必须使用首次调用委派的临时资格。
    begin()
    assert post(client, command("finish")) == {"ids": [row["id"]]}
    begin()
    entry = access(client, entry, True, [])
    revoked = post(client, command("finish"), 403)
    assert (
        revoked["type"].endswith("/permission-denied")
        and "permission_request" not in revoked
    )
    post(client, scan, 403)
    assert post(client, load) == expected
    if entry["id"] == "lab.probe.main":
        entry = access(client, entry, True, ["records.read"])
        begin()
        result = client.post(CALLS, json=command("crash"))
        assert result.status_code in (503, 504), result.status_code
        host.wait(entry["id"], "Ready")
        old = entry
        entry = online(client, old["id"], previous_policy=old["policy_revision"])
        assert entry["app_revision"] == old["app_revision"]
        assert page_for(client, old) == page
        assert (
            client.put(
                f"{GRANTS}/{old['id']}",
                json={
                    "base_policy_revision": old["policy_revision"],
                    "enabled": False,
                    "granted_permissions": [],
                },
            ).status_code
            == 409
        )
        assert post(client, load) == expected
        begin()
        assert post(client, command("finish")) == {"ids": [row["id"]]}
    off = access(client, entry, False, [])
    post(client, load, 403)
    access(client, off, True, [])
    assert post(client, load) == expected
    host.command(f"disable {entry['id']}")
    assert "Graceful" in host.wait(entry["id"], "Stopped")
    online(client, entry["id"], absent=True)
    post(client, load, 503)
    grant = next(
        g
        for g in client.get(GRANTS).raise_for_status().json()["grants"]
        if g["id"] == entry["id"]
    )
    assert (
        client.delete(
            f"{GRANTS}/{entry['id']}",
            params={"base_policy_revision": grant["policy_revision"]},
        ).status_code
        == 204
    )
    assert all(
        g["id"] != entry["id"]
        for g in client.get(GRANTS).raise_for_status().json()["grants"]
    )
    host.command(f"enable {entry['id']}")
    host.wait(entry["id"], "Ready")
    entry = online(client, entry["id"])
    assert not entry["enabled"] and entry["app_revision"] == load["app_revision"]
    post(client, load, 403)
    entry = access(client, entry, True, [])
    assert page_for(client, entry) == page
    assert post(client, load) == expected
    print(
        f"{entry['id']}：双账号隔离、临时授权、撤权、错误映射、停启重读通过。",
        flush=True,
    )
    return load, expected


def assemble(root: Path, name: str, service: str) -> None:
    source = root / "packages" / name
    shutil.copytree(PROBE, source, ignore=shutil.ignore_patterns("__pycache__"))
    for file in (source / "package.toml", source / "probe.page.json"):
        file.write_text(
            file.read_text()
            .replace('id = "probe"', f'id = "{name}"')
            .replace("lab.probe", service)
        )
    for name_in_core in ("tenon_sdk.py", "TENON-LICENSE"):
        shutil.copyfile(root / "packages/core" / name_in_core, source / name_in_core)
    runner = source / "run"
    runner.write_text(
        f'#!/bin/sh\ncd -- "${{0%/*}}" || exit 1\nexec {shlex.quote(sys.executable)} -B -E -S -u ./probe.py\n'
    )
    runner.chmod(0o700)


def online(
    client: httpx2.Client,
    name: str,
    *,
    previous_policy: str | None = None,
    absent: bool = False,
) -> Object:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        items = client.get(MODULES).raise_for_status().json()["modules"]
        entry = next((m for m in items if m["id"] == name), None)
        if absent and entry is None:
            return {}
        if not absent and entry and entry["policy_revision"] != previous_policy:
            return entry
        time.sleep(0.03)
    raise RuntimeError("应用目录未完成切换")


def wait_apps(client: httpx2.Client, count: int = 1) -> list[Object]:
    end = time.monotonic() + 8
    while True:
        modules = client.get(MODULES).raise_for_status().json()["modules"]
        assert [m["id"] for m in modules] == sorted(m["id"] for m in modules)
        apps = [m for m in modules if m["role"] == "app"]
        if len(apps) == count:
            return apps
        if time.monotonic() >= end:
            raise RuntimeError("应用服务未就绪")
        time.sleep(0.03)


def scenario(binary: Path, root: Path, dsn: str) -> None:
    packages = root / "packages"
    runtime = root / "runtime"
    subprocess.run(
        [sys.executable, "-EBs", "-m", "tools.tenon_packages", packages],
        check=True,
        timeout=30,
    )
    assemble(root, "probe", "lab.probe")
    cli = [str(binary), "--root", str(runtime)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = root / "ear.toml"
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n',
        encoding="utf-8",
    )
    initialized = subprocess.check_output(
        [sys.executable, "-EBs", "main.py", "--config", config, "--init"],
        text=True,
        timeout=30,
    )
    instance = str(UUID(initialized.strip().split("：")[-1]))

    def install(folder: Path) -> None:
        report = subprocess.check_output(
            [*cli, "inspect", folder], text=True, timeout=15
        )
        (fingerprint,) = re.findall(
            r"^fingerprint=(sha256-v1:[a-f0-9]{64})$", report, re.MULTILINE
        )
        manage(
            "install", str(folder), "--approve", "--expected-fingerprint", fingerprint
        )

    installed: list[str] = []
    try:
        for folder, package in (
            ("core", "ear.core"),
            ("probe", "lab.probe"),
        ):
            install(packages / folder)
            installed.append(package)
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path = {json.dumps(str(config))}\n", encoding="utf-8"
        )
        manage("grant", CORE, "provide", "ear.context")
        manage("enable", CORE)
        manage("grant", "lab.probe.main", "consume", "ear.context")
        manage("grant", "lab.probe.main", "provide", "ear.app")
        manage("grant", CORE, "consume", "ear.app")
        manage("enable", "lab.probe.main")
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as client,
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as other,
        ):
            with running(cli) as host:
                host.wait(CORE, "Ready")
                assert client.get("/info").json()["instance_id"] == instance
                assert client.get(MODULES).status_code == 401
                account(client, "alpha")
                account(other, "beta")
                meta = capture(SAMPLE)
                client.put(
                    f"{API}/raw-data/{meta['id']}",
                    data={"metadata": json.dumps(meta)},
                    files={"file": ("sample.csv", SAMPLE)},
                ).raise_for_status()
                (probe,) = wait_apps(client)
                load, expected = exercise(client, other, probe, host)
                before_restart = online(client, probe["id"])
            with running(cli) as host:
                host.wait(CORE, "Ready")
                (restarted,) = wait_apps(client)
                assert (
                    restarted["id"] == load["app_id"]
                    and restarted["app_revision"] == load["app_revision"]
                    and restarted["policy_revision"]
                    != before_restart["policy_revision"]
                )
                assert (
                    client.put(
                        f"{GRANTS}/{restarted['id']}",
                        json={
                            "base_policy_revision": before_restart["policy_revision"],
                            "enabled": False,
                            "granted_permissions": [],
                        },
                    ).status_code
                    == 409
                )
                assert (
                    post(client, load) == expected
                    and post(other, load)["marker"] is None
                )
                assert len(client.get(API + "/records").json()["items"]) == 1
                print("宿主重启后主体标记保持隔离，Core 记录可读。", flush=True)
            # Core 已安装并重启过。再装一个发布时未知的服务和一个同名但不同身份的提供者。
            novel = "lab.new_" + uuid7().hex
            for name, svc in (("late", novel), ("parallel", "lab.probe")):
                assemble(root, name, svc)
                install(packages / name)
                installed.append("lab." + name)
                module = f"lab.{name}.main"
                manage("grant", module, "consume", "ear.context")
                manage("grant", module, "provide", "ear.app")
                manage("enable", module)
            with running(cli) as host:
                host.wait(CORE, "Ready")
                current = {m["id"]: m for m in wait_apps(client, 3)}
                exercise(client, other, current["lab.late.main"], host)
                exercise(client, other, current["lab.parallel.main"], host)
                assert load["app_revision"] == current[load["app_id"]]["app_revision"]
                assert post(client, load) == expected
                print(
                    "未重装 Core：新增随机服务可调用；同逻辑服务的另一模块没有接管原账号分区。",
                    flush=True,
                )
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("验收时必须启用断言")
    cli = argparse.ArgumentParser(description="应用网关合成联调，不接受外部实例地址")
    cli.add_argument("--tenon", required=True, type=Path)
    binary = cli.parse_args().tenon.resolve(strict=True)
    with TemporaryDirectory(prefix="ear-app-", dir="/tmp") as tmp:
        root = Path(tmp)
        with postgres(root / "socket"):
            scenario(binary, root, new_test_database(root / "socket"))
