"""在新的输出目录装配两份本地源码包；不读取实例配置，也不安装或启动服务。"""

import argparse
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CORE_FILES = (
    "app_api.py",
    "app_catalog.py",
    "app_models.py",
    "app_ui.py",
    "app_gateway.py",
    "auth.py",
    "common.py",
    "config.py",
    "database.py",
    "errors.py",
    "event_query.py",
    "main.py",
    "processing.py",
    "processing_api.py",
    "processing_worker.py",
    "raw_api.py",
    "raw_models.py",
    "raw_query.py",
    "raw_storage.py",
    "record_api.py",
    "record_base.py",
    "record_format.py",
    "record_models.py",
    "record_storage.py",
    "request_limits.py",
    "tenon_core.py",
    "tenon_rpc.py",
)
PROCESSOR_FILES = ("conversation_processor.py", "tenon_conversation.py", "tenon_rpc.py")


def build(output: Path) -> None:
    output.mkdir(mode=0o700)
    for name, files, entry in (
        ("core", CORE_FILES, "tenon_core.py"),
        ("conversation", PROCESSOR_FILES, "tenon_conversation.py"),
    ):
        target = output / name
        target.mkdir(mode=0o700)
        for filename in files:
            shutil.copyfile(ROOT / filename, target / filename)
        if name == "core":
            (target / "app_schemas").mkdir()
            for schema in ("page.schema.json", "call.schema.json"):
                shutil.copyfile(
                    ROOT / "app_schemas" / schema, target / "app_schemas" / schema
                )
        shutil.copyfile(ROOT / "tenon" / name / "package.toml", target / "package.toml")
        # 本地开发包绑定构建时的解释器。不能 resolve venv 中的 python 符号链接。
        python = shlex.quote(sys.executable)
        runner = target / "run"
        flags = "-B -E -s -u" if name == "core" else "-B -E -S -u"
        runner.write_text(
            f"#!/bin/sh\nexec {python} {flags} ./{entry}\n", encoding="utf-8"
        )
        runner.chmod(0o700)


def build_daily(target: Path) -> None:
    """只装配日报应用；保留 E 版的模块身份、服务和私有文档目录。"""
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        src = Path(tmp)
        package = ROOT / "apps" / "daily_report"
        for asset in ("package.toml", "report.page.json"):
            shutil.copyfile(package / asset, src / asset)
        code = src / "apps" / "daily_report"
        code.mkdir(parents=True)
        for filename in ("service.py", "selection.py", "store.py"):
            shutil.copyfile(package / filename, code / filename)
        _stage_app(src, target, "-m apps.daily_report.service")


def _stage_app(src: Path, target: Path, entry: str) -> None:
    from app_deploy import stage

    for common in ("tenon_rpc.py", "dated_documents.py"):
        shutil.copyfile(ROOT / common, src / common)
    runner = src / "run"
    runner.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -E -S -u {entry}\n",
        encoding="utf-8",
    )
    runner.chmod(0o700)
    stage(src, target)


def build_examples(output: Path) -> None:
    from tempfile import TemporaryDirectory

    build_daily(output / "report")
    with TemporaryDirectory() as tmp:
        src = Path(tmp)
        for filename in ("package.toml", "rehearsal.page.json"):
            shutil.copyfile(ROOT / "examples" / "rehearsal" / filename, src / filename)
        shutil.copyfile(ROOT / "examples" / "dated_app.py", src / "dated_app.py")
        _stage_app(src, output / "rehearsal", "./dated_app.py")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成两个 Tenon 本机开发包")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--examples", action="store_true", help="同时装配两个演示应用，仅供合成数据联调"
    )
    parser.add_argument(
        "--daily-only", action="store_true", help="只输出一份日报交付包"
    )
    args = parser.parse_args()
    if args.daily_only:
        if args.examples:
            parser.error("--daily-only 与 --examples 互斥")
        build_daily(args.output)
    else:
        build(args.output)
    if args.examples:
        build_examples(args.output)
