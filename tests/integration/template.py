"""运行已审阅的官方模板业务断言；只替换旧版外部库和独立 CLI 装配步骤。"""

import argparse
import os
import runpy
import socket
import subprocess
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.integration.source import CORE, install, install_core
from tests.integration.tenon import initialize


def exercise(binary: Path, template: Path, root: Path) -> None:
    # 显式信任整个测试检出（包括不属于交付包的测试代码），不可用于不受信的第三方包。
    tests = runpy.run_path(str(template / "tests/live.py"))
    doc = tomllib.loads((template / "package.toml").read_text())
    prefix = f"{doc['package']['namespace']}.{doc['package']['id']}."
    cli = [str(binary), "--root", str(root)]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    install_core(binary, root)
    instance = initialize(cli, port)
    install(cli, template)
    installed = tests["installed_package"](root, prefix[:-1])
    tests["verify_delivery"](installed, doc["package"])
    grants: set[tuple[str, str, str]] = set()
    modules = {m["id"]: prefix + m["id"] for m in doc["modules"]}
    for module in doc["modules"]:
        identity = modules[module["id"]]
        tests["prewarm"](root, installed, identity, "./launch")
        for service in module["provides"]:
            grants.update([(identity, "provide", service), (CORE, "consume", service)])
        for requirement in module.get("requires", []):
            service = requirement["service"]
            grants.update([(CORE, "provide", service), (identity, "consume", service)])
    for grant in sorted(grants):
        subprocess.run([*cli, "grant", *grant], check=True, timeout=15)
    for name in (CORE, *modules.values()):
        subprocess.run([*cli, "enable", name], check=True, timeout=15)
    client = tests["Client"]
    with tests["running"](cli, port, instance):
        tests["exercise"](client(port), modules["text_count"])
        tests["exercise_stats"](
            client(port), modules["record_count"], modules["text_count"]
        )
        first, second, other = client(port), client(port), client(port)
        saved = tests["exercise_app"](first, second, other, modules["daylist"])
    with tests["running"](cli, port, instance):
        tests["check_restart"](first, second, other, modules["daylist"], saved)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenon", type=Path, required=True)
    parser.add_argument("--trusted-template", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or os.geteuid() == 0:
        parser.error("请使用非 root 账号，不要禁用断言")
    with TemporaryDirectory(dir="/tmp", prefix="eupho-trio-") as tmp:
        exercise(
            args.tenon.resolve(strict=True),
            args.trusted_template.resolve(strict=True),
            Path(tmp),
        )
