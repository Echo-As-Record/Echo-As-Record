"""真实 Tenon、回环 HTTP、日报与临时服务变体。所有数据和运行目录均为临时合成。"""

import argparse
import json
import shutil
import socket
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2
from pydantic import SecretStr

from src.ear_core.config import StorageConfig
from src.ear_core.database import open_database
from src.ear_core.modules.installation import publish, requirements, stage
from src.ear_core.modules.models import Object
from tests.integration.server import postgres
from tests.integration.tenon import API, CORE, Console, running, upload
from tests.support import new_test_database
from tests.test_auth import ACCOUNT, CREDENTIALS, LOGIN, REGISTER, bearer
from tests.test_processing import conversation
from tools.tenon_packages import build, build_daily

DAY = "2026-12-21"
MODULES = API + "/modules"
CALLS = API + "/app-calls"


def account(client: httpx2.Client, name: str) -> None:
    client.post(REGISTER, json=ACCOUNT | {"username": name}).raise_for_status()
    result = (
        client.post(LOGIN, json=CREDENTIALS | {"username": name})
        .raise_for_status()
        .json()
    )
    client.headers.update(bearer(result["access_token"]))


def module_path(entry: Object) -> str:
    return f"{MODULES}/{entry['installation_id']}"


def access(
    client: httpx2.Client, entry: Object, enabled: bool, grants: list[str]
) -> Object:
    return (
        client.put(
            module_path(entry) + "/access",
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
        "installation_id": entry["installation_id"],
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
    # 根据页面映射构造业务输入，不按模块名、字段名或方法名选择逻辑。
    path = module_path(entry)
    assert not entry["enabled"] and entry["availability"] == "available"
    assert (
        client.get(f"{path}/resources/{entry['app_revision']}/default").status_code
        == 403
    )
    initial = entry
    entry = access(client, entry, True, [])
    assert (
        client.put(
            path + "/access",
            json={
                "enabled": False,
                "base_policy_revision": initial["policy_revision"],
                "granted_permissions": [],
            },
        ).status_code
        == 409
    )
    page = page_for(client, entry)
    doc = page["document"]["source"].split(".")[-1]
    column = page["document"]["list_field"]
    layout = page["content"][0]["content"][0]
    view = {"view.date": DAY, "view.timezone": "UTC"}
    load = envelope(entry, page, "load", view)
    assert post(client, load)[doc] is None
    assert post(other, load, 403)["type"].endswith("/module-disabled")
    second = other.get(path).raise_for_status().json()
    access(other, second, True, [])
    items = [
        {
            layout.get("key", "id"): str(uuid7()),
            **{f["bind"].split(".")[1]: f"合成条目 {i}" for f in layout["edit"]},
        }
        for i in (1, 2)
    ]
    values = view | {
        "draft.id": str(uuid7()),
        "draft.base_revision": None,
        "draft.list": items,
    }
    first = envelope(entry, page, "save", values)
    saved = post(client, first)
    assert saved[column] == items and post(client, first) == saved
    assert post(other, load)[doc] is None
    assert post(client, load | {"method": "internal_only"}, 404)["type"].endswith(
        "/method-not-exported"
    )
    post(client, load | {"app_revision": str(uuid7())}, 409)
    post(client, load | {"arguments": {"user_id": 1}}, 422)
    moved = envelope(
        entry,
        page,
        "save",
        values | {"draft.base_revision": saved["revision"], "draft.list": items[::-1]},
    )
    updated = post(client, moved)
    assert post(client, load)[doc] == updated and updated[column] == items[::-1]
    assert post(client, envelope(entry, page, "save", values), 409)["type"].endswith(
        "/revision-conflict"
    )
    assert post(client, first) == saved and post(client, load)[doc] == updated
    index = envelope(
        entry, page, "index", {"view.start_date": DAY, "view.end_date": "2026-12-22"}
    )
    assert list(post(client, index).values()) == [[DAY]]
    if "generate" in page["calls"]:
        request = envelope(
            entry,
            page,
            "generate",
            view | {"data.id": updated["id"], "data.revision": updated["revision"]},
        )
        denied = post(client, request, 403)["permission_request"]
        assert (
            denied["missing_permissions"] == ["records.read"]
            and denied["installation_id"] == entry["installation_id"]
        )
        assert (
            denied["method"] == request["method"] and post(client, load)[doc] == updated
        )
        entry = access(client, entry, True, denied["missing_permissions"])
        receipt = post(client, request, 202)
        assert receipt["status"] == "running" and receipt["task_id"]
        generation = page["document"]["generation"].split(".")[-1]
        deadline = time.monotonic() + 12
        while True:
            result = post(client, load)
            state = result[generation]
            if state["status"] != "running":
                assert state["status"] == "idle", state
                break
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert (
            result[doc]["id"] == updated["id"]
            and result[doc]["revision"] != updated["revision"]
        )
        updated = result[doc]
        assert len(updated[column]) == 1 and post(client, request, 202) == receipt
        entry = access(client, entry, True, [])
        post(client, request, 403)
        assert post(client, load)[doc] == updated
    off = access(client, entry, False, [])
    post(client, load, 403)
    access(client, off, True, [])
    assert post(client, load)[doc] == updated
    host.command(f"disable {entry['id']}")
    assert "Graceful" in host.wait(entry["id"], "Stopped")
    assert client.get(path).raise_for_status().json()["availability"] == "unavailable"
    post(client, load, 503)
    host.command(f"enable {entry['id']}")
    host.wait(entry["id"], "Ready")
    assert post(client, load)[doc] == updated
    print(
        f"{entry['id']}：双账号隔离、编辑排序、冲突与重放、停启重读通过。", flush=True
    )
    return load, updated


def wait_apps(client: httpx2.Client, count: int = 1) -> list[Object]:
    end = time.monotonic() + 8
    while True:
        modules = client.get(MODULES).raise_for_status().json()["modules"]
        assert [m["id"] for m in modules] == sorted(m["id"] for m in modules)
        apps = [m for m in modules if m["role"] == "app"]
        if len(apps) == count and all(m["availability"] == "available" for m in apps):
            return apps
        if time.monotonic() >= end:
            raise RuntimeError("应用服务未就绪")
        time.sleep(0.03)


def scenario(binary: Path, root: Path, dsn: str) -> None:
    packages = root / "packages"
    runtime = root / "runtime"
    build(packages)
    build_daily(packages / "report")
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
    db = open_database(
        StorageConfig(dsn=SecretStr(dsn), directory="files"), root, initialize=True
    )
    installed: list[str] = []
    try:
        for folder, package in (
            ("core", "ear.core"),
            ("report", "ear.daily_report"),
        ):
            manage("install", str(packages / folder), "--approve")
            installed.append(package)
            if folder != "core":
                publish(db, packages / folder)
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path = {json.dumps(str(config))}\n", encoding="utf-8"
        )
        supplement = root / "requires.toml"
        supplement.write_text(requirements(db), encoding="utf-8")
        manage("set-requires", CORE, str(supplement))
        manage("grant", CORE, "provide", "ear.context")
        manage("enable", CORE)
        manage("grant", "ear.daily_report.main", "consume", "ear.context")
        manage("grant", "ear.daily_report.main", "provide", "ear.reports")
        manage("grant", CORE, "consume", "ear.reports")
        manage("enable", "ear.daily_report.main")
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as client,
            httpx2.Client(base_url=url, trust_env=False, timeout=10) as other,
        ):
            with running(cli) as host:
                host.wait(CORE, "Ready")
                assert client.get("/info").json()["instance_id"] == str(db.instance_id)
                assert client.get(MODULES).status_code == 401
                account(client, "alpha")
                account(other, "beta")
                upload(client, conversation("user"))
                (report,) = wait_apps(client)
                load, expected = exercise(client, other, report, host)
            with running(cli) as host:
                host.wait(CORE, "Ready")
                (m,) = wait_apps(client)
                page = page_for(client, m)
                doc = page["document"]["source"].split(".")[-1]
                assert (
                    post(client, load)[doc] == expected
                    and post(other, load)[doc] is None
                )
                delete = envelope(
                    m,
                    page,
                    "delete",
                    {
                        "view.date": DAY,
                        "data.id": expected["id"],
                        "data.revision": expected["revision"],
                    },
                )
                assert post(client, delete) == post(client, delete) == {"deleted": True}
                assert post(client, load)[doc] is None
                assert len(client.get(API + "/records").json()["items"]) == 1
                print(
                    "宿主重启后日报私有文档保留；删除不影响 Core 记录。",
                    flush=True,
                )
            # Core 已安装并重启过。再装一个发布时未知的服务和一个同名但不同身份的提供者。
            novel = "demo.new_" + uuid7().hex
            for name, svc in (("late", novel), ("parallel", "ear.reports")):
                source = root / name
                shutil.copytree(
                    packages / "report",
                    source,
                    ignore=shutil.ignore_patterns("ear-delivery.json"),
                )
                manifest = source / "package.toml"
                manifest.write_text(
                    manifest.read_text()
                    .replace('id = "daily_report"', f'id = "{name}"')
                    .replace("ear.reports", svc)
                )
                # 只改临时副本的模块名和服务名，不在生产入口加入测试参数。
                service = source / "modules/daily_report/service.py"
                service.write_text(
                    service.read_text()
                    .replace("ear.daily_report.main", f"ear.{name}.main")
                    .replace("ear.reports", svc)
                )
                page_path = source / "report.page.json"
                page_path.write_text(page_path.read_text().replace("ear.reports", svc))
                stage(source, packages / name)
                manage("install", str(packages / name), "--approve")
                installed.append("ear." + name)
                publish(db, packages / name)
                module = f"ear.{name}.main"
                manage("grant", module, "consume", "ear.context")
                manage("grant", module, "provide", svc)
                manage("enable", module)
            deps = requirements(db)
            assert deps.count("ear.reports") == 1 and novel in deps
            supplement.write_text(deps, encoding="utf-8")
            manage("set-requires", CORE, str(supplement))
            manage("grant", CORE, "consume", novel)
            with running(cli) as host:
                host.wait(CORE, "Ready")
                current = {m["id"]: m for m in wait_apps(client, 3)}
                exercise(client, other, current["ear.late.main"], host)
                exercise(client, other, current["ear.parallel.main"], host)
                assert post(client, load)[doc] is None
                print(
                    "未重装 Core：新增随机服务可调用；同服务的另一模块没有接管原安装或文档。",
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
