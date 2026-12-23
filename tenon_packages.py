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


def build_examples(output: Path) -> None:
    from tempfile import TemporaryDirectory

    from app_deploy import stage

    for name in ("report", "rehearsal"):
        with TemporaryDirectory() as tmp:
            src = Path(tmp)
            for f in ("package.toml", f"{name}.page.json"):
                shutil.copyfile(ROOT / "examples" / name / f, src / f)
            shutil.copyfile(ROOT / "examples" / "dated_app.py", src / "dated_app.py")
            shutil.copyfile(ROOT / "tenon_rpc.py", src / "tenon_rpc.py")
            runner = src / "run"
            runner.write_text(
                f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -E -S -u ./dated_app.py\n",
                encoding="utf-8",
            )
            runner.chmod(0o700)
            stage(src, output / name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成两个 Tenon 本机开发包")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--examples", action="store_true", help="同时装配两个演示应用，仅供合成数据联调"
    )
    args = parser.parse_args()
    build(args.output)
    if args.examples:
        build_examples(args.output)
