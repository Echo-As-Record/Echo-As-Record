"""从受信源码安装独立 Records，在临时实例核对静态归档与用户数据边界。"""

import argparse
import io
import json
import os
import shutil
import socket
import subprocess
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2

from tests.integration.app import access, envelope, online, page_for, post
from tests.integration.source import CORE, init_runtime, install, install_core
from tests.integration.tenon import API, account, initialize, running
from tests.test_raw_api import SAMPLE, capture

APP = "eupho.records.main"


def exercise(a: httpx2.Client, b: httpx2.Client, source: Path) -> None:
    account(a, "alpha")
    account(b, "beta")
    entry = online(a, APP)
    assert list(entry["exports"]) == ["browse"]
    entry = access(a, entry, True, [])
    data = page_for(a, entry)
    with zipfile.ZipFile(io.BytesIO(data)) as bundle:
        assert set(bundle.namelist()) == {
            "index.html",
            "reader.js",
            "reader.css",
            "shore.svg",
        }
        for name in bundle.namelist():
            assert bundle.read(name) == (source / "web" / name).read_bytes()
    browse = envelope(entry, "browse", {})
    denied = post(a, browse, 403)["permission_request"]
    assert denied["missing_permissions"] == ["records.read"] and "service" not in denied
    entry = access(a, entry, True, ["records.read"])
    access(b, online(b, APP), True, ["records.read"])
    empty: dict[str, object] = {"items": [], "next_cursor": None}
    assert post(a, browse) == post(b, browse) == empty
    # 合成采集走兼容入口，确认新旧前缀共用本人记录，而非第二套存储。
    for _ in range(12):
        meta = capture(SAMPLE)
        a.put(
            f"/api/dev0-2/raw-data/{meta['id']}",
            data={"metadata": json.dumps(meta)},
            files={"file": ("sample.csv", SAMPLE)},
        ).raise_for_status()
    assert len(a.get("/api/dev0-1/records").raise_for_status().json()["items"]) == 12
    assert a.get("/api/dev0-2/processing").status_code == 200
    first = post(a, browse)
    assert len(first["items"]) == 10 and first["next_cursor"]
    second = post(a, envelope(entry, "browse", {"cursor": first["next_cursor"]}))
    assert len(second["items"]) == 2 and second["next_cursor"] is None
    rows = first["items"] + second["items"]
    assert len({x["id"] for x in rows}) == 12
    assert all(
        set(x) == {"id", "type", "content", "started_at", "ended_at"} for x in rows
    )
    assert post(b, browse) == empty
    assert (
        post(a, envelope(entry, "browse", {"limit": 99}), 422)["app_error"]["code"]
        == "invalid-input"
    )
    post(a, envelope(entry, "other", {}), 404)
    access(a, entry, True, [])
    post(a, browse, 403)
    assert post(b, browse) == empty
    print("Records：ZIP 与源码一致，旧通道收件、两账号隔离、分页和撤权通过。")


def scenario(binary: Path, source: Path, root: Path) -> None:
    cli = init_runtime(binary, root)

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], timeout=30, check=True, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    install_core(cli, root)
    try:
        install(cli, source)
        try:
            (installed,) = (root / "packages/eupho.records").iterdir()
            cache = root / "cache" / APP
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            if seed := os.environ.get("EUPHO_TEST_SEED"):
                shutil.copytree(
                    Path(seed) / "uv-cache", cache / "uv-cache", symlinks=True
                )
            subprocess.run(
                ["./launch", "--prewarm"],
                cwd=installed,
                env={"TENON_MODULE_CACHE": str(cache)},
                stdin=subprocess.DEVNULL,
                check=True,
                timeout=300,
            )
            instance = initialize(cli, port, legacy=True)
            for mid, role, svc in [
                (CORE, "provide", "eupho.context"),
                (CORE, "consume", "eupho.app"),
                (APP, "provide", "eupho.app"),
                (APP, "consume", "eupho.context"),
            ]:
                manage("grant", mid, role, svc)
            manage("enable", CORE)
            manage("enable", APP)

            def client() -> httpx2.Client:
                return httpx2.Client(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=12
                )

            with running(cli) as host, client() as a, client() as b:
                host.wait(CORE, "Ready", timeout=40)
                host.wait(APP, "Ready", timeout=45)
                info = a.get("/info").raise_for_status().json()
                assert info["mode"] == "normal" and info["instance_id"] == instance
                assert set(info["api_versions"]) == {
                    API.removeprefix("/api/"),
                    "dev0-2",
                    "dev0-1",
                }
                exercise(a, b, source)
        finally:
            manage("uninstall", "eupho.records", "--cascade")
    finally:
        manage("uninstall", "eupho.core", "--cascade")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--trusted-records",
        type=Path,
        required=True,
        help="已审阅的 Records 源码目录，验收将实际安装并执行它",
    )
    parser.add_argument("--tenon", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or os.geteuid() == 0:
        parser.error("需要非 root 用户并启用断言")
    with TemporaryDirectory(prefix="eupho-records-", dir="/tmp") as tmp:
        scenario(
            args.tenon.resolve(strict=True),
            args.trusted_records.resolve(strict=True),
            Path(tmp) / "runtime",
        )
