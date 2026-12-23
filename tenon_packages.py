"""在新的输出目录装配两份本地源码包；不读取实例配置，也不安装或启动服务。"""

import argparse
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CORE_FILES = (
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
        shutil.copyfile(ROOT / "tenon" / name / "package.toml", target / "package.toml")
        # 本地开发包绑定构建时的解释器。不能 resolve venv 中的 python 符号链接。
        python = shlex.quote(sys.executable)
        runner = target / "run"
        flags = "-B -E -s -u" if name == "core" else "-B -E -S -u"
        runner.write_text(
            f"#!/bin/sh\nexec {python} {flags} ./{entry}\n", encoding="utf-8"
        )
        runner.chmod(0o700)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成两个 Tenon 本机开发包")
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
