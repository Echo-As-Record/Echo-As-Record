"""阶段 F 演示。真实 HTTP、PostgreSQL、Tenon、Core、Processor 与日报 App；只生成合成数据。"""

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

from app_deploy import publish, requirements, stage
from app_integration import MODULES, access, account, envelope, page_for, post
from app_models import Object
from config import StorageConfig
from database import open_database
from integration import postgres
from report_demo import render
from tenon_integration import API, CORE, PROCESSOR, Console, running
from tenon_packages import build, build_daily
from test_raw_api import capture
from test_support import new_test_database

REPORT = "ear.daily_report.main"
DAY = "2026-12-23"
ZONE = "Asia/Shanghai"
SAMPLES = (
    (
        "00:30",
        "把新学的三个法语动词整理成复习卡。",
        "按原形、过去分词和例句分栏，方便晚间自测。",
    ),
    (
        "02:00",
        "把上传重试和权限撤销的验收结果整理进组会材料。",
        "两项分开说明：重试不重复建档，撤权后拒绝新调用。",
    ),
    (
        "05:20",
        "试着用一个反例说明点态收敛和一致收敛的区别。",
        "可以从闭区间 [0,1] 上的 xⁿ 入手。",
    ),
    (
        "09:30",
        "今晚排练把第二首换到开场，保留原来的返场曲。",
        "曲单顺序已经整理成开场、主体和返场三段。",
    ),
    ("13:00", "明早出发前记得带充电器和纸质讲义。", "两件物品已列入出门检查清单。"),
)


def upload_and_process(client: httpx2.Client, sample: tuple[str, str, str]) -> None:
    stamp, question, answer = sample
    start = f"{DAY}T{stamp}:00Z"
    end = f"{DAY}T{stamp}:30Z"
    messages = [
        {
            "id": str(index),
            "role": role,
            "timestamp": f"{DAY}T{stamp}:{index:02}Z",
            "content": text,
        }
        for index, (role, text) in enumerate(
            (
                ("user", question),
                ("tool", "不应进入报告的工具输出"),
                ("assistant", answer),
            )
        )
    ]
    fragment = {
        "agent": "demo",
        "session_id": "synthetic-" + stamp,
        "timezone": ZONE,
        "started_at": start,
        "ended_at": end,
        "messages": messages,
    }
    data = json.dumps(fragment, ensure_ascii=False).encode()
    source = capture(data) | {
        "type": "agent_conversation",
        "format": "demo.conversation.v1",
        "file_name": "synthetic.json",
        "media_type": "application/json",
        "timezone": ZONE,
        "started_at": start,
        "ended_at": end,
        "capture_note": None,
    }
    path = f"{API}/raw-data/{source['id']}"
    for status in (201, 200):
        result = client.put(
            path,
            data={"metadata": json.dumps(source)},
            files={"file": ("synthetic.json", data)},
        )
        assert (
            result.status_code == status and result.json()["sha256"] == source["sha256"]
        )
    deadline = time.monotonic() + 12
    while True:
        task = (
            client.get(f"{path}/processing/{PROCESSOR}")
            .raise_for_status()
            .json()["latest"]
        )
        if task["status"] == "succeeded":
            assert task["result_count"] == 2 and task["attempts"] == 1
            return
        assert task["status"] in ("queued", "running") and time.monotonic() < deadline
        time.sleep(0.05)


class Client:
    def __init__(self, http: httpx2.Client, entry: Object):
        self.http = http
        self.entry = entry
        self.page = page_for(http, entry)

    def grant(self, enabled: bool) -> None:
        self.entry = access(
            self.http, self.entry, True, ["records.read"] if enabled else []
        )

    def load(self, stamp: str = DAY) -> Object:
        return post(
            self.http, envelope(self.entry, self.page, "load", {"view.date": stamp})
        )

    def wait(self, state: str) -> Object:
        end = time.monotonic() + 15
        while True:
            value = self.load()
            if value["generation"]["status"] == state:
                return value
            if time.monotonic() > end or value["generation"]["status"] != "running":
                raise RuntimeError(f"unexpected generation: {value['generation']}")
            time.sleep(0.05)

    def generate(self, report: Object | None) -> Object:
        return envelope(
            self.entry,
            self.page,
            "generate",
            {
                "view.date": DAY,
                "view.timezone": ZONE,
                "data.id": report["id"] if report else None,
                "data.revision": report["revision"] if report else None,
            },
        )

    def save(self, old: Object | None) -> Object:
        return post(
            self.http,
            envelope(
                self.entry,
                self.page,
                "save",
                {
                    "view.date": DAY,
                    "draft.id": old["id"] if old else str(uuid7()),
                    "draft.base_revision": old["revision"] if old else None,
                    "draft.list": [
                        {
                            "id": str(uuid7()),
                            "title": "人工修订",
                            "content": "必须保留这份修改。",
                        }
                    ],
                },
            ),
        )


def normal(client: Client, other: Client) -> Object:
    assert (
        client.load()["report"] is None and client.load("2026-12-24")["report"] is None
    )
    req = client.generate(None)
    prompt = post(client.http, req, 403)["permission_request"]
    assert prompt["missing_permissions"] == ["records.read"]
    client.grant(True)
    # 不给 App 任何登录凭据。关闭发起请求的 HTTP 连接后，用同一账号的新连接核对。
    with httpx2.Client(
        base_url=client.http.base_url,
        headers=dict(client.http.headers),
        trust_env=False,
        timeout=10,
    ) as short:
        receipt = post(short, req, 202)
    assert receipt == post(client.http, req, 202)
    first = client.wait("idle")["report"]
    assert first and len(first["items"]) == len(SAMPLES)
    assert other.load()["report"] is None
    assert "工具输出" not in json.dumps(first, ensure_ascii=False)
    edited = client.save(first)
    assert post(client.http, req, 202) == receipt and client.load()["report"] == edited
    post(client.http, client.generate(first), 409)
    again = client.generate(edited)
    assert post(client.http, again, 202)["task_id"] != receipt["task_id"]
    regenerated = client.wait("idle")["report"]
    assert (
        regenerated["id"] == first["id"]
        and regenerated["revision"] != edited["revision"]
    )
    assert {r["id"] for r in regenerated["items"]}.isdisjoint(
        r["id"] for r in first["items"] + edited["items"]
    )
    client.grant(False)
    post(client.http, again, 403)
    assert client.load()["report"] == regenerated
    # 另一个没有记录的账号可以手写；请求生成失败不可覆盖原文。
    manual = other.save(None)
    other.grant(True)
    post(other.http, other.generate(manual), 202)
    failed = other.wait("failed")
    assert failed["report"] == manual and failed["generation"]["reason"] == "no-records"
    return regenerated


def gate_worker(folder: Path, gate: Path) -> None:
    # 仅修改本测试的未安装副本。真实交付包没有这些闸门或退出指令。
    path = folder / "apps/daily_report/selection.py"
    with path.open("a", encoding="utf-8") as script:
        script.write(f"""
import os,time as clock
from pathlib import Path
_original=select_items
def select_items(records,zone):
    gate=Path({str(gate)!r})
    mode=(gate/'mode').read_text()
    (gate/(mode+'-seen')).touch()
    end=clock.monotonic()+12
    while not (gate/(mode+'-release')).is_file():
        if clock.monotonic()>end:raise ValueError
        clock.sleep(.02)
    if mode=='crash':os._exit(3)
    return _original(records,zone)
""")


def races(client: Client, gate: Path, host: Console) -> None:
    client.grant(True)
    old = client.save(None)
    for mode in ("edit", "revoke", "crash"):
        (gate / "mode").write_text(mode)
        req = client.generate(old)
        accepted = post(client.http, req, 202)
        deadline = time.monotonic() + 10
        while not (gate / (mode + "-seen")).exists():
            assert time.monotonic() < deadline
            time.sleep(0.04)
        assert client.load() == {"report": old, "generation": accepted}
        assert post(client.http, req, 202) == accepted
        assert post(client.http, client.generate(old), 409)["type"].endswith(
            "/generation-running"
        )
        if mode == "edit":
            old = client.save(old)
        elif mode == "revoke":
            client.grant(False)
        (gate / (mode + "-release")).touch()
        if mode == "crash":
            # 先观察旧进程失效，再等待 Tenon 拉起新的实例。
            deadline = time.monotonic() + 8
            while any(
                line.startswith(REPORT + " Ready ") for line in host.command("status")
            ):
                assert time.monotonic() < deadline
                time.sleep(0.02)
            host.wait(REPORT, "Ready")
            assert client.wait("failed")["generation"]["reason"] == "interrupted"
            assert post(client.http, req, 202) == accepted
            assert client.load()["generation"]["status"] == "failed"
        if mode == "revoke":
            assert client.wait("failed")["generation"]["reason"] == "access-unavailable"
            client.grant(True)
        assert client.load()["report"] == old
    (gate / "mode").write_text("retry")
    (gate / "retry-release").touch()
    post(client.http, client.generate(old), 202)
    assert client.wait("idle")["report"]["id"] == old["id"]
    print(
        "故障验收：手改、收权、进程崩溃均保留原文；旧回执不重跑，明确重试成功。",
        flush=True,
    )


def scenario(tenon: Path, root: Path, dsn: str, fault: bool) -> Object | None:
    packages = root / "packages"
    runtime = root / "runtime"
    gate = root / "gates"
    build(packages)
    report = packages / "report"
    if fault:
        gate.mkdir()
        build_daily(packages / "original")
        source = root / "fixture"
        shutil.copytree(
            packages / "original",
            source,
            ignore=shutil.ignore_patterns("ear-delivery.json"),
        )
        gate_worker(source, gate)
        stage(source, report)
    else:
        build_daily(report)
    cli = [str(tenon), "--root", str(runtime)]

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], check=True, timeout=12, stdout=subprocess.DEVNULL)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = root / "synthetic.toml"
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n',
        encoding="utf-8",
    )
    db = open_database(
        StorageConfig(dsn=SecretStr(dsn), directory="files"), root, initialize=True
    )
    installed: list[str] = []
    try:
        for name, package in (
            ("core", "ear.core"),
            ("conversation", "demo.conversation"),
            ("report", "ear.daily_report"),
        ):
            manage("install", str(packages / name), "--approve")
            installed.append(package)
        publish(db, report)
        (runtime / "config" / f"{CORE}.toml").write_text(
            f"config_path = {json.dumps(str(config))}\n", encoding="utf-8"
        )
        path = root / "requires.toml"
        path.write_text(requirements(db), encoding="utf-8")
        manage("set-requires", CORE, str(path))
        for provider, consumer, service in (
            (CORE, PROCESSOR, "ear.processing"),
            (PROCESSOR, CORE, "demo.processor"),
            (CORE, REPORT, "ear.context"),
            (REPORT, CORE, "ear.reports"),
        ):
            manage("grant", provider, "provide", service)
            manage("grant", consumer, "consume", service)
        for module in (CORE, PROCESSOR, REPORT):
            manage("enable", module)
        url = f"http://127.0.0.1:{port}"
        with (
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as http,
            httpx2.Client(base_url=url, trust_env=False, timeout=12) as beta,
        ):
            with running(cli) as host:
                for module in (CORE, PROCESSOR, REPORT):
                    host.wait(module, "Ready")
                assert http.get("/info").json()["instance_id"] == str(db.instance_id)
                account(http, "alpha")
                account(beta, "beta")

                def entry(c: httpx2.Client, module: str) -> Object:
                    return next(
                        m
                        for m in c.get(MODULES).raise_for_status().json()["modules"]
                        if m["id"] == module
                    )

                access(http, entry(http, PROCESSOR), True, [])
                client = Client(http, access(http, entry(http, REPORT), True, []))
                other = Client(beta, access(beta, entry(beta, REPORT), True, []))
                samples = SAMPLES[:1] if fault else SAMPLES
                for sample in samples:
                    upload_and_process(http, sample)
                rows = (
                    http.get(API + "/records", params={"limit": 100})
                    .raise_for_status()
                    .json()["items"]
                )
                assert len(rows) == 3 * len(samples)
                if fault:
                    races(client, gate, host)
                    return None
                generated = normal(client, other)
            with running(cli) as host:
                host.wait(REPORT, "Ready")
                assert client.load()["report"] == generated
                assert len(http.get(API + "/records").json()["items"]) == len(rows)
                print(
                    f"合成对话 {len(samples)} 份 → 记录 {len(rows)} 条 → 日报 {len(generated['items'])} 项；重启后逐项一致。",
                    flush=True,
                )
                return generated
    finally:
        for package in reversed(installed):
            manage("uninstall", package, "--cascade")


def verify(binary: Path) -> Object:
    with TemporaryDirectory(prefix="ear-report-", dir="/tmp") as tmp:
        root = Path(tmp)
        with postgres(root / "socket"):
            normal_root = root / "normal"
            normal_root.mkdir()
            report = scenario(
                binary, normal_root, new_test_database(root / "socket"), False
            )
            assert report is not None
            fault_root = root / "faults"
            fault_root.mkdir()
            scenario(binary, fault_root, new_test_database(root / "socket"), True)
            return report


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("验收必须启用断言")
    cli = argparse.ArgumentParser(
        description="合成对话到日报的真实本机联调，拒绝已有实例地址"
    )
    cli.add_argument("--tenon", type=Path, required=True)
    cli.add_argument(
        "--output", type=Path, help="可选：新建合成日报 JSON，不覆盖已有文件"
    )
    cli.add_argument("--html", type=Path, help="可选：新建离线合成日报演示页面")
    options = cli.parse_args()
    report = verify(options.tenon.resolve(strict=True))
    for n, row in enumerate(report["items"], 1):
        print(f"{n}. {row['title']}\n{row['content']}\n")
    if options.output:
        with options.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    if options.html:
        with options.html.open("x", encoding="utf-8") as output:
            output.write(render(report, len(SAMPLES), len(SAMPLES) * 3))
