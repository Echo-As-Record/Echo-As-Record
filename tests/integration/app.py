"""真实 Tenon、回环 HTTP、受控合成应用与临时服务变体。所有数据和运行目录均为临时合成。"""

import argparse
import hashlib
import json
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid7

import httpx2

from src.eupho_core.modules.models import Object
from tests.integration import live_processor
from tests.integration.server import processor_access
from tests.integration.source import (
    CORE,
    init_runtime,
    install,
    install_core,
    sdk_probe,
)
from tests.integration.tenon import (
    API,
    SERVICE,
    Console,
    initialize,
    running,
    wait_module,
)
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


def page_for(client: httpx2.Client, entry: Object, key: str = "default") -> bytes:
    response = client.get(
        f"{module_path(entry)}/frontends/{entry['app_revision']}/{key}"
    ).raise_for_status()
    assert response.headers["content-type"] == "application/zip"
    data = response.content
    meta = entry["frontend"][key]
    assert (
        len(data) == meta["size"] and hashlib.sha256(data).hexdigest() == meta["sha256"]
    )
    return data


def envelope(entry: Object, method: str, arguments: Object) -> Object:
    return {
        "app_id": entry["id"],
        "app_revision": entry["app_revision"],
        "method": method,
        "arguments": arguments,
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
        client.get(f"{path}/frontends/{entry['app_revision']}/default").status_code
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
    load = envelope(entry, "get", {})
    empty = {"provider": entry["id"], "marker": None}
    assert post(client, load) == empty
    assert post(other, load, 403)["type"].endswith("/module-disabled")
    second = online(other, entry["id"])
    access(other, second, True, ["records.read"])
    write = envelope(
        entry,
        "mark",
        {"request_id": str(uuid7()), "subject": "private input", "user_id": 88},
    )
    assert post(client, write) == {"echo": write["arguments"]}
    expected = empty | {"marker": write["arguments"]["request_id"]}
    assert post(client, load) == expected and post(other, load) == empty
    assert post(client, load | {"method": "internal_only"}, 404)["type"].endswith(
        "/method-not-exported"
    )
    post(client, load | {"app_revision": str(uuid7())}, 422)
    post(client, load | {"app_revision": "0" * 64}, 409)
    post(client, load | {"service": "lab.probe"}, 422)

    def command(name: str) -> Object:
        return load | {"arguments": {"command": name}}

    assert post(client, command("conflict"), 422)["app_error"]["code"] == "stale-marker"
    assert post(client, command("leak"), 502)["type"].endswith("/invalid-app-result")
    blob = envelope(entry, "blob", {})
    binary = blob | {"response_type": "binary"}
    assert client.post(CALLS, json=binary).raise_for_status().content == b"probe"
    png = client.post(
        CALLS, json=binary | {"arguments": {"png": True}}
    ).raise_for_status()
    assert (
        png.headers["content-type"] == "image/png"
        and png.headers["content-length"] == "69"
    )
    assert (
        hashlib.sha256(png.content).hexdigest()
        == png.headers["Eupho-Content-SHA256"]
        == "d69816b759d930c3649c23f4afb813a57049f05cdc0687f06263b937539ad4ff"
    )
    post(client, binary | {"arguments": {"truncate": True}}, 502)
    for data in (b"", b"abc" * 400000):
        for mode in (blob, binary):
            result = client.post(
                CALLS,
                data={"metadata": json.dumps(mode)},
                files={"file": ("probe.bin", data, "application/octet-stream")},
            ).raise_for_status()
            sha = hashlib.sha256(data).hexdigest()
            if mode == binary:
                assert (
                    result.content == data
                    and result.headers["Eupho-Content-SHA256"] == sha
                )
            else:
                assert result.json() == {"size": len(data), "sha256": sha}
    scan = envelope(entry, "scan", {})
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

    assert post(client, envelope(entry, "defer", {}), 202) == {"pending": True}
    entry = access(client, entry, True, [])
    post(client, scan, 403)
    assert post(client, load) == expected
    if entry["id"] == "lab.probe.main":
        entry = access(client, entry, True, ["records.read"])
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
        assert post(client, scan) == {"ids": [row["id"]]}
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


def exercise_submission(client: httpx2.Client, entry: Object, original: str) -> None:
    readers = ["processing.read", "raw_data.read_metadata"]
    entry = access(client, entry, True, readers)
    preview = envelope(entry, "preview_processing_batch", {"request": {}})
    plan = post(client, preview)
    (item,) = plan["items"]
    # 首次上传时处理器还未安装；已有 partial 历史的另一份原件不应入选。
    assert not plan["has_more"] and item["raw_data_id"] == original
    assert item["processor"] == live_processor.ID
    batch = envelope(
        entry,
        "submit_processing_batch",
        {"request": {"items": [item], "preview_token": plan["preview_token"]}},
    )
    denied = post(client, batch, 403)["permission_request"]
    assert denied["missing_permissions"] == ["processing.submit"]
    history = f"{API}/processing?raw_data_id={original}"
    assert not client.get(history).raise_for_status().json()["items"]

    entry = access(client, entry, True, [*readers, "processing.submit"])
    receipt = post(client, batch)
    assert post(client, batch) == receipt
    done = live_processor.wait(client, history, "succeeded")
    assert receipt == {
        "items": [
            {
                "request_id": item["request_id"],
                "processing_id": done["id"],
                "error": None,
            }
        ]
    }
    assert not post(client, preview)["items"]

    # 显式单项重处理创建新批次，不复用补处理的 request_id。
    request = item | {"request_id": str(uuid7()), "retry_processing_id": None}
    again = post(client, envelope(entry, "submit_processing", {"request": request}))
    assert again["id"] != done["id"] and again["raw_data_id"] == original
    assert live_processor.wait(client, history, "succeeded")["id"] == again["id"]
    rows = client.get(history).raise_for_status().json()["items"]
    assert [row["id"] for row in rows] == [again["id"], done["id"]]
    print("context 3.1：预览、确认补处理、同请求重发和单项重处理通过。", flush=True)


def exercise_context(
    client: httpx2.Client, other: httpx2.Client, original: str
) -> None:
    wait_module(client, live_processor.ID)
    processor_access(client, live_processor.ID, True)
    task = live_processor.wait(
        client, live_processor.put(client, b"partial"), "partial"
    )
    entry = online(client, "lab.parallel.main")
    tasks = envelope(entry, "read_processing", {"filter": {}})
    originals = envelope(entry, "read_raw_data", {"filter": {}})
    for request, permission in (
        (tasks, "processing.read"),
        (originals, "raw_data.read_metadata"),
    ):
        denied = post(client, request, 403)["permission_request"]
        assert denied["missing_permissions"] == [permission]

    entry = access(client, entry, True, ["processing.read"])
    assert post(client, envelope(entry, "read_processors", {})) == {
        "items": [wait_module(client, live_processor.ID)],
        "next_cursor": None,
    }
    assert post(client, tasks) == {"items": [task], "next_cursor": None}
    detail = client.get(f"{API}/processing/{task['id']}").raise_for_status().json()
    assert detail["partial"]["gaps"] and "gaps" not in task["partial"]
    assert (
        post(client, envelope(entry, "get_processing", {"processing_id": task["id"]}))
        == detail
    )
    post(client, originals, 403)

    entry = access(client, entry, True, ["raw_data.read_metadata"])
    post(client, tasks, 403)
    page = client.get(f"{API}/raw-data").raise_for_status().json()
    for row in page["items"]:
        del row["user_id"]
    assert post(client, originals) == page
    raw_id = task["raw_data_id"]
    raw = client.get(f"{API}/raw-data/{raw_id}").raise_for_status().json()
    del raw["user_id"]
    assert post(client, envelope(entry, "get_raw_data", {"raw_data_id": raw_id})) == raw

    access(
        other,
        online(other, entry["id"]),
        True,
        ["processing.read", "raw_data.read_metadata"],
    )
    assert (
        post(other, tasks)
        == post(other, originals)
        == {"items": [], "next_cursor": None}
    )
    print(
        "context 3.1：处理器、部分成功批次、原件元数据、独立授权和账号隔离通过。",
        flush=True,
    )
    exercise_submission(client, entry, original)


def exercise_raw_files(client: httpx2.Client, other: httpx2.Client) -> None:
    entry = online(client, "lab.parallel.main")
    content = bytes(range(256)) * 5000  # 超过普通 RPC 帧上限和 Pipe 缓冲。
    metadata = capture(content)
    for field in ("source_type", "source_id", "capture_device_id"):
        del metadata[field]
    raw_id = metadata["id"]
    path = f"{API}/raw-data/{raw_id}"
    put = envelope(entry, "put_raw_data", {"metadata": metadata})
    read = envelope(entry, "open_raw_data", {"raw_data_id": raw_id})
    for request, permission in (
        (put, "raw_data.create"),
        (read, "raw_data.read_content"),
    ):
        denied = post(client, request, 403)["permission_request"]
        assert denied["missing_permissions"] == [permission]
    entry = access(client, entry, True, ["raw_data.create"])
    post(client, read, 403)

    def upload() -> Object:
        return (
            client.post(
                CALLS,
                data={"metadata": json.dumps(put)},
                files={"file": ("sample.csv", content, "text/csv")},
            )
            .raise_for_status()
            .json()
        )

    receipt = upload()
    assert upload() == receipt
    row = client.get(path).raise_for_status().json()
    assert row["source_type"] == "app" and row["source_id"] == row["capture_device_id"]
    assert receipt == {
        k: row[k] for k in ("id", "file_size_bytes", "sha256", "uploaded_at")
    }
    assert row["sha256"] == metadata["sha256"]
    assert client.get(path + "/file").raise_for_status().content == content
    history = f"{API}/processing?raw_data_id={raw_id}"
    live_processor.wait(client, history, "succeeded")
    assert len(client.get(history).raise_for_status().json()["items"]) == 1
    rows = (
        client.get(f"{API}/records?raw_data_id={raw_id}")
        .raise_for_status()
        .json()["items"]
    )
    assert [r["type"] for r in rows].count("base") == 1

    entry = access(client, entry, True, ["raw_data.read_content"])
    post(client, put, 403)
    post(client, envelope(entry, "get_raw_data", {"raw_data_id": raw_id}), 403)
    assert post(client, read) == {
        "raw_data_id": raw_id,
        "file_size_bytes": len(content),
        "offset": 0,
        "size": len(content),
        "sha256": metadata["sha256"],
    }
    part = "bytes=17-150000"
    http = client.get(path + "/file", headers={"Range": part})
    assert http.status_code == 206 and http.content == content[17:150001]
    assert post(client, read | {"arguments": read["arguments"] | {"range": part}}) == {
        "raw_data_id": raw_id,
        "file_size_bytes": len(content),
        "offset": 17,
        "size": len(http.content),
        "sha256": hashlib.sha256(http.content).hexdigest(),
    }
    access(other, online(other, entry["id"]), True, ["raw_data.read_content"])
    assert post(other, read, 422)["app_error"]["code"] == "not-found"
    access(client, entry, True, [])
    post(client, read, 403)
    print(
        "context 3.2：原件 Pipe 上传、重试与派发、整件与范围读取、撤权及账号隔离通过。",
        flush=True,
    )


def exercise_histogram(
    client: httpx2.Client, other: httpx2.Client, original: str
) -> None:
    query = {
        "raw_data_id": original,
        "type": ["base"],
        "start": "2026-12-17T17:59:00+08:00",
        "end": "2026-12-17T18:02:00+08:00",
        "interval_seconds": 60,
    }
    for account, count in ((client, 1), (other, 0)):
        entry = access(
            account, online(account, "lab.bins.main"), True, ["records.read"]
        )
        request = envelope(entry, "record_histogram", {"filter": query})
        assert post(account, request) == {
            "start": "2026-12-17T09:59:00.000000Z",
            "end": "2026-12-17T10:02:00.000000Z",
            "interval_seconds": 60,
            "counts": [0, count, 0],
            "total": count,
        }
    print("Context 3.3：记录时间分布、空桶和账号隔离通过。", flush=True)


def exercise_parity(client: httpx2.Client, original: str) -> None:
    entry = online(client, "lab.parallel.main")
    directory = client.get(MODULES).raise_for_status().json()
    definitions = directory["permission_definitions"]
    assert all(p in definitions for p in entry["requested_permissions"])
    assert definitions["records.delete"]["risk"] == "destructive"
    entry = access(
        client,
        entry,
        True,
        [
            "records.read",
            "records.update",
            "raw_data.read_metadata",
            "processing.read",
            "processing.submit",
        ],
    )

    def call(method: str, **arguments: object) -> Object:
        return post(client, envelope(entry, method, arguments))

    for collection, method in (
        ("records", "record_stats"),
        ("raw-data", "raw_data_stats"),
        ("processing", "processing_stats"),
    ):
        expected = client.get(f"{API}/{collection}/stats").raise_for_status().json()
        assert expected["total"] and call(method, filter={}) == expected
    for catalog in ("types", "formats"):
        names = client.get(f"{API}/records/{catalog}").raise_for_status().json()
        assert call("read_record_" + catalog) == names
    (base,) = (
        client.get(f"{API}/records?type=base&raw_data_id={original}")
        .raise_for_status()
        .json()["items"]
    )
    key = base["id"]
    del base["user_id"]
    assert call("get_record", record_id=key) == base
    changed = call(
        "update_record",
        record_id=key,
        base_revision=base["revision"],
        confirmed=True,
        changes={"content": "已核对的合成内容"},
    )
    assert (
        changed["evidence"] == "user_stated" and changed["revision"] != base["revision"]
    )
    remove = {"record_id": key, "base_revision": changed["revision"], "confirmed": True}
    denied = post(client, envelope(entry, "delete_record", remove), 403)
    assert denied["permission_request"]["missing_permissions"] == ["records.delete"]
    entry = access(
        client, entry, True, [*entry["granted_permissions"], "records.delete"]
    )
    assert call("delete_record", **remove) == {}
    assert client.get(f"{API}/records/{key}").status_code == 404
    assert client.get(f"{API}/raw-data/{original}").status_code == 200

    failed_url = live_processor.put(client, b"bad-digest")
    failed = live_processor.wait(client, failed_url, "failed")
    for mode, ids in (
        ("retry", {"processing_ids": [failed["id"]]}),
        ("reprocess", {"raw_data_ids": [original]}),
    ):
        plan = call(
            "preview_processing_batch",
            request={"mode": mode, "processor": live_processor.ID, **ids},
        )
        assert plan["count"] == 1 and not plan["skipped_ids"]
        body = {
            "mode": mode,
            "items": plan["items"],
            "preview_token": plan["preview_token"],
            "confirmed": True,
            "confirmed_count": 1,
        }
        result = call("submit_processing_batch", request=body)
        assert (
            client.post(f"{API}/processing/batch", json=body).raise_for_status().json()
            == result
        )
        task_id = result["items"][0]["processing_id"]
        assert task_id and (task_id == plan["items"][0]["processing_id"]) == (
            mode == "retry"
        )
        if mode == "retry":
            assert (
                live_processor.wait(client, failed_url, "failed")["attempts"]
                == failed["attempts"] + 1
            )
        else:
            assert (
                live_processor.wait(
                    client, f"{API}/processing?raw_data_id={original}", "succeeded"
                )["id"]
                == task_id
            )
    print(
        "Context 3.2：动态授权目录、记录读写、统计、批量重试/重处理及跨入口重发通过。",
        flush=True,
    )


def assemble(root: Path, name: str, minimum: str = "3.0") -> None:
    source = root / name
    shutil.copytree(PROBE, source, ignore=shutil.ignore_patterns("__pycache__"))
    file = source / "package.toml"
    manifest = file.read_text().replace('id = "probe"', f'id = "{name}"')
    assert 'version = "3.0"' in manifest
    file.write_text(manifest.replace('version = "3.0"', f'version = "{minimum}"'))
    sdk_probe(source, "./probe.py")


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


def scenario(binary: Path, root: Path) -> None:
    runtime = root / "runtime"
    assemble(root, "probe")
    cli = init_runtime(binary, runtime)

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=15, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    installed: list[str] = []
    try:
        install_core(cli, runtime)
        installed.append("eupho.core")
        install(cli, root / "probe")
        installed.append("lab.probe")
        instance = initialize(cli, port)

        manage("grant", CORE, "provide", "eupho.context")
        manage("enable", CORE)
        manage("grant", "lab.probe.main", "consume", "eupho.context")
        manage("grant", "lab.probe.main", "provide", "eupho.app")
        manage("grant", CORE, "consume", "eupho.app")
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
            # 同名方法由不同模块提供，不能串用其他账号或绑定。
            for name, minimum in (
                ("late", "3.1"),
                ("parallel", "3.2"),
                ("bins", "3.3"),
            ):
                assemble(root, name, minimum)
                install(cli, root / name)
                installed.append("lab." + name)
                module = f"lab.{name}.main"
                manage("grant", module, "consume", "eupho.context")
                manage("grant", module, "provide", "eupho.app")
                manage("enable", module)
            live_processor.provider(root / "processor")
            install(cli, root / "processor")
            installed.append("lab.hash")
            manage("grant", CORE, "provide", "eupho.task_context")
            manage("grant", live_processor.ID, "consume", "eupho.task_context")
            manage("grant", CORE, "consume", SERVICE)
            manage("grant", live_processor.ID, "provide", SERVICE)
            manage("enable", live_processor.ID)
            with running(cli) as host:
                host.wait(CORE, "Ready")
                current = {m["id"]: m for m in wait_apps(client, 4)}
                exercise(client, other, current["lab.late.main"], host)
                exercise(client, other, current["lab.parallel.main"], host)
                assert load["app_revision"] == current[load["app_id"]]["app_revision"]
                assert post(client, load) == expected
                print(
                    "未重装 Core：新增应用可调用；同名方法的另一模块没有接管原账号分区。",
                    flush=True,
                )
                legacy = access(
                    client,
                    online(client, "lab.late.main"),
                    True,
                    ["raw_data.read_metadata"],
                )
                legacy_call = envelope(
                    legacy, "get_raw_data", {"raw_data_id": meta["id"]}
                )
                assert post(client, legacy_call)["sha256"] == meta["sha256"]
                exercise_histogram(client, other, str(meta["id"]))
                exercise_context(client, other, str(meta["id"]))
                exercise_raw_files(client, other)
                exercise_parity(client, str(meta["id"]))
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("验收时必须启用断言")
    cli = argparse.ArgumentParser(description="应用网关合成联调，不接受外部实例地址")
    cli.add_argument("--tenon", required=True, type=Path)
    binary = cli.parse_args().tenon.resolve(strict=True)
    with TemporaryDirectory(prefix="eupho-app-", dir="/tmp") as tmp:
        root = Path(tmp)
        scenario(binary, root)
