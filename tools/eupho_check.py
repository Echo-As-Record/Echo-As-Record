"""本地模块验收：package 静态检查源码包或成品；动态模式必须显式批准受信指纹。"""

import argparse
import json
import os
import re
import socket
import subprocess
import time
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from tenon_sdk import Frame

from src.eupho_core.processing.registry import RETIRED
from tests.integration.app import access, envelope, page_for, post
from tests.integration.server import postgres, processor_access
from tests.integration.source import CORE, install_core
from tests.integration.tenon import API, account, running
from tests.support import initialize_test_instance, new_test_database
from tests.test_raw_api import capture


@dataclass(frozen=True)
class Target:
    name: str
    role: str
    context: str | None
    startup_timeout_ms: int = 30_000


def targets(manifest: Frame) -> list[Target]:
    """这里只检查 Eupho 服务关系；包结构、入口、版本合法性由 Tenon 检查。"""
    package = manifest["package"]
    result: list[Target] = []
    for module in manifest["modules"]:
        name = f"{package['namespace']}.{package['id']}.{module['id']}"
        provides = module.get("provides", {})
        roles = {"eupho.processor", "eupho.app", "eupho.collector"}.intersection(
            provides
        )
        if not roles:
            continue
        if len(roles) != 1 or name == CORE or name in RETIRED:
            raise ValueError(f"{name}: 角色冲突或身份保留")
        service = roles.pop()
        if service == "eupho.collector" or "2.0" not in provides[service]:
            raise ValueError(f"{name}: 不支持的角色或服务版本")
        role = service.split(".")[1]
        reverse = "eupho.task_context" if role == "processor" else "eupho.context"
        dependency = next(
            (r for r in module.get("requires", []) if r["service"] == reverse), None
        )
        if role == "processor" and (
            dependency is None or dependency.get("optional", False)
        ):
            raise ValueError(f"{name}: 缺少必要的 {reverse}")
        if dependency is not None and dependency["version"] != "3.0":
            raise ValueError(f"{name}: {reverse} 应要求 3.0")
        result.append(
            Target(
                name,
                role,
                reverse if dependency else None,
                module.get("startup_timeout_ms", Target.startup_timeout_ms),
            )
        )
    if not result:
        raise ValueError("没有可检查的 App 或 Processor")
    return result


def inspect(cli: list[str], source: Path) -> tuple[str, list[Target]]:
    report = subprocess.check_output(
        [*cli, "inspect", str(source)], text=True, timeout=30
    )
    (fingerprint,) = re.findall(
        r"^fingerprint=(sha256-v1:[a-f0-9]{64})$", report, re.MULTILINE
    )
    with (source / "package.toml").open("rb") as stream:
        modules = targets(tomllib.load(stream))
    return fingerprint, modules


def selected(
    options: argparse.Namespace, fingerprint: str, modules: list[Target]
) -> Target:
    if not options.approve or options.approve != fingerprint:
        raise ValueError("动态验收须先审核成品，再用 --approve 传入相符的指纹")
    matches = [
        t
        for t in modules
        if t.role == options.mode and options.module in (None, t.name)
    ]
    if len(matches) != 1:
        raise ValueError("须匹配唯一角色与完整 --module，不能猜测目标")
    return matches[0]


def check_processor(
    c: httpx2.Client, target: Target, options: argparse.Namespace
) -> None:
    if options.input is None:
        print("处理器已准入；未指定合成样本，未执行任务。")
        return
    if not options.type or not options.media_type or not options.input.is_file():
        raise ValueError("指定合成样本时必须提供普通文件、--type 和 --media-type")
    with options.input.open("rb") as source:
        data = source.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024:
        raise ValueError("验收样本限 16 MiB")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = (
        start + timedelta(milliseconds=options.duration_ms)
        if options.duration_ms
        else None
    )
    meta = capture(data) | {
        "type": options.type,
        "media_type": options.media_type,
        "format": options.format,
        "file_name": None,
        "timezone": "UTC",
        "started_at": start.isoformat(),
        "ended_at": end.isoformat() if end else None,
        "capture_note": None,
    }
    processor_access(c, target.name, True)
    c.put(
        f"{API}/raw-data/{meta['id']}",
        data={"metadata": json.dumps(meta)},
        files={"file": ("synthetic.bin", data)},
    ).raise_for_status()
    deadline = time.monotonic() + options.timeout
    while True:
        tasks: list[Frame] = (
            c.get(
                f"{API}/processing",
                params={"raw_data_id": str(meta["id"]), "processor": target.name},
            )
            .raise_for_status()
            .json()["items"]
        )
        if len(tasks) != 1:
            raise ValueError("派单数不是 1，请检查描述、格式和样本类型")
        task = tasks[0]
        if task["status"] not in ("queued", "running"):
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("等待任务超时，未重发")
        time.sleep(0.12)
    if task["status"] != "succeeded":
        raise ValueError(f"合成任务未成功：{task['status']}，未重发")
    print(f"合成任务成功：{task['result_count']} 条记录（不判断业务正确性）。")


def check_app(c: httpx2.Client, entry: Frame, allow_records: bool) -> None:
    grants = ["records.read"] if allow_records else []
    if not set(grants) <= set(entry["requested_permissions"]):
        raise ValueError("不能授予未声明的记录读取权限")
    entry = access(c, entry, True, grants)
    page = page_for(c, entry)
    values = {
        "view.date": "2026-01-01",
        "view.start_date": "2026-01-01",
        "view.end_date": "2026-01-02",
    }
    for slot in ("index", "load"):
        post(c, envelope(entry, page, slot, values))
    print("App 已准入，默认页面、index、load 通过；未调用写操作。")


def exercise(
    cli: list[str],
    root: Path,
    source: Path,
    target: Target,
    options: argparse.Namespace,
) -> None:
    runtime = root / "runtime"
    config = root / "synthetic.toml"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    dsn = new_test_database(root / "socket")
    config.write_text(
        f'[server]\nport={port}\n[auth]\nregistration_enabled=true\n[storage]\ndsn={json.dumps(dsn)}\ndirectory="files"\n'
    )
    instance = initialize_test_instance(config)
    install_core(options.tenon.resolve(strict=True), runtime)
    (runtime / "config" / f"{CORE}.toml").write_text(
        f"config_path = {json.dumps(str(config))}\n"
    )

    def manage(*args: str) -> None:
        subprocess.run([*cli, *args], timeout=30, check=True, stdout=subprocess.DEVNULL)

    # 只安装静态检查的那个指纹。绝不根据第二次 inspect 结果自动批准外部包。
    manage(
        "install", str(source), "--approve", "--expected-fingerprint", options.approve
    )
    service = f"eupho.{target.role}"
    manage("grant", CORE, "consume", service)
    manage("grant", target.name, "provide", service)
    if target.context:
        manage("grant", CORE, "provide", target.context)
        manage("grant", target.name, "consume", target.context)
    manage("enable", CORE)
    manage("enable", target.name)
    with (
        running(cli) as host,
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15
        ) as c,
    ):
        host.wait(CORE, "Ready")
        # 源码入口可能要下载解释器；让宿主裁定启动是否超时，另留状态观测余量。
        host.wait(target.name, "Ready", timeout=target.startup_timeout_ms / 1000 + 5)
        if c.get("/info").raise_for_status().json()["instance_id"] != str(instance):
            raise RuntimeError("临时实例身份不符")
        account(c, "euphocheck")
        deadline = time.monotonic() + 12
        while True:
            entries: list[Frame] = (
                c.get(f"{API}/modules").raise_for_status().json()["modules"]
            )
            entry = next(
                (
                    e
                    for e in entries
                    if e["id"] == target.name and e["role"] == target.role
                ),
                None,
            )
            if entry:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("未进入业务目录，请检查 describe 和依赖许可")
            time.sleep(0.1)
        if entry.get("has_settings"):
            c.get(f"{API}/users/me/module-settings/{target.name}").raise_for_status()
        if target.role == "app":
            check_app(c, entry, options.allow_records)
        else:
            check_processor(c, target, options)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_subparsers(dest="mode", required=True)
    for kind in ("package", "processor", "app"):
        p = modes.add_parser(kind, allow_abbrev=False)
        p.add_argument("source", type=Path)
        p.add_argument("--tenon", type=Path, required=True)
        if kind == "package":
            continue
        p.add_argument("--module", help="完整 Module ID")
        p.add_argument(
            "--approve", required=True, help="受信包指纹；将运行本地代码，并非安全沙箱"
        )
        if kind == "processor":
            p.add_argument("--input", type=Path, help="仅使用合成样本，最多 16 MiB")
            p.add_argument("--type")
            p.add_argument("--format")
            p.add_argument("--media-type")
            p.add_argument("--duration-ms", type=int)
            p.add_argument("--timeout", type=int, default=60)
        else:
            p.add_argument(
                "--allow-records",
                action="store_true",
                help="在临时账号授予 records.read",
            )
    args = parser.parse_args()
    if not __debug__ or os.getuid() == 0:
        parser.error("须用非 root 账号且不能禁用断言")
    if args.mode == "processor" and (
        not 1 <= args.timeout <= 1800
        or (args.duration_ms is not None and not 1 <= args.duration_ms <= 86400000)
    ):
        parser.error("超时需为 1–1800 秒，样本时长需为 1–86400000 毫秒")
    with TemporaryDirectory(prefix="eupho-check-") as tmp:
        root = Path(tmp).resolve()
        cli = [str(args.tenon.resolve(strict=True)), "--root", str(root / "runtime")]
        if args.source.is_symlink():
            parser.error("源目录不能是符号链接")
        source = args.source.resolve(strict=True)
        fingerprint, modules = inspect(cli, source)
        for item in modules:
            print(item.name, item.role)
        print(f"fingerprint={fingerprint}", flush=True)
        if args.mode != "package":
            target = selected(args, fingerprint, modules)
            with postgres(root / "socket"):
                exercise(cli, root, source, target, args)
            print("临时宿主与数据库已退出。")


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
        httpx2.HTTPError,
    ) as exc:
        raise SystemExit(f"验收失败：{exc}") from None
