"""在独立临时根目录运行真实 Tenon 和 Ear 的只读应用。"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREVIEW = HERE.parent
FIXTURES = PREVIEW / "fixtures"
SOURCE = "demo.trial.source"
APP = "demo.reader.main"
DRIVER = "demo.trial.driver"
SERVICES = ("records", "metadata", "content")


def stage(folder, name, src, script):
    dest = folder / name
    dest.mkdir()
    shutil.copyfile(src / "package.toml", dest / "package.toml")
    shutil.copyfile(PREVIEW / "runtime.py", dest / "runtime.py")
    # Tenon 清空环境变量，给临时包指定当前解释器的绝对路径。
    body = (src / script).read_text(encoding="utf-8")
    program = dest / script
    program.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    program.chmod(0o700)
    return dest


def check(binary, folder, grants):
    root = folder / "root"
    cli = [binary, "--root", root]

    def run(*args):
        subprocess.run([*cli, *args], check=True, timeout=10, stdout=subprocess.DEVNULL)

    app = stage(folder, "reader", PREVIEW / "examples/minimal-app", "main.py")
    trial = stage(folder, "trial", HERE, "peer.py")
    for name in ("basic.records.json", "basic.metadata.json", "conversations/basic.json"):
        shutil.copyfile(FIXTURES / name, trial / Path(name).name)
    for package in (app, trial):
        run("install", package, "--approve")
    for service in SERVICES:
        run("grant", SOURCE, "provide", "demo." + service)
    for service in grants:
        run("grant", APP, "consume", "demo." + service)
    run("grant", APP, "provide", "demo.reader")
    run("grant", DRIVER, "consume", "demo.reader")
    run("enable", SOURCE)
    run("enable", DRIVER)
    result = root / "data" / DRIVER / "result.json"
    status = folder / "status"
    with (
        status.open("w") as log,
        subprocess.Popen([*cli, "run"], stdin=subprocess.PIPE, stdout=log, text=True) as host,
    ):

        def wait(condition):
            end = time.monotonic() + 10
            while not condition():
                if host.poll() is not None or time.monotonic() > end:
                    raise RuntimeError("Tenon trial incomplete: " + status.read_text()[-500:])
                print("status", file=host.stdin, flush=True)
                time.sleep(0.05)

        try:
            # 可选服务全部就绪后再启动只处理一次调用的示例应用。
            wait(lambda: SOURCE + " Ready " in status.read_text())
            print("enable " + APP, file=host.stdin, flush=True)
            wait(result.exists)
        finally:
            if host.poll() is None:
                print("stop", file=host.stdin, flush=True)
                try:
                    host.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    host.kill()
                    raise
    if host.returncode:
        raise RuntimeError("Tenon shutdown failed")
    expected = {
        "records": {"items": json.loads((FIXTURES / "basic.records.json").read_bytes())},
        "metadata": {"items": [json.loads((FIXTURES / "basic.metadata.json").read_bytes())]},
        "content": {"text": (FIXTURES / "conversations/basic.json").read_text(encoding="utf-8")},
    }
    for key in set(SERVICES) - set(grants):
        expected[key] = {"error": "unavailable"}
    if json.loads(result.read_bytes()) != expected:
        raise RuntimeError("unexpected application result or permission scope")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("tenon", type=Path)
    args = parser.parse_args()
    for profile in ((), ("records",), SERVICES):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            check(args.tenon.resolve(strict=True), Path(tmp), profile)
            print("PASS", ",".join(profile) or "none")
