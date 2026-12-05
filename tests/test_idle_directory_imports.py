"""Cold mapped directory helpers should only load the lifecycle substrate."""

import subprocess
import sys
from pathlib import Path


def test_cold_directory_imports():
    runtime = Path(__file__).resolve().parents[1] / "deploy" / "account-runtime"
    program = """import sys
sys.path.insert(0, sys.argv[1])
import managed_directory_worker as worker
assert worker._request(b'{"v":1,"op":"runtime_status","subject":"demo"}\\n')["subject"] == "demo"
heavy = {"ear_api.upstream", "ear_api.models", "ear_storage_client.remote", "ear_extraction.domain"}
assert not heavy.intersection(sys.modules)
from ear_api.upstream import GatewayError
assert GatewayError is worker.GatewayError
"""
    subprocess.run([sys.executable, "-I", "-c", program, str(runtime)], check=True)
