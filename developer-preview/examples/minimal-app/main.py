#!/usr/bin/env python3
"""只读 App 业务入口；本例不要求真实客户端或 UI。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime import serve


def read(method, arguments, call):
    if method != "inspect":
        raise ValueError("unknown method")
    # 由宿主提供本次唯一目标 ID；无需通过列举权限获取它。
    result = {}
    for name, action, params in [
        ("records", "list", {}),
        ("metadata", "list", {}),
        ("content", "read", {"raw_data_id": arguments["raw_data_id"]}),
    ]:
        try:
            result[name] = call("demo." + name, action, params)
        except ValueError:
            result[name] = {"error": "unavailable"}
    return result


if __name__ == "__main__":
    serve(read)
