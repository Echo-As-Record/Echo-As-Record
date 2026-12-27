#!/usr/bin/env -S python3 -ISB
"""E1 双文件夹具：只回答能力探测；不包含数据访问和任务执行。"""

import json
import os
import sys
from typing import Any

DESCRIPTION = {
    "inputs": [{"type": "imu", "unformatted": True}],
    "outputs": [
        {"type": "reading", "format": "lab.reading.v1", "evidence": "computed"}
    ],
    "formats": [
        {
            "name": "lab.reading.v1",
            "definition": {
                "type": "object",
                "properties": {"count": {"type": "integer", "minimum": 0}},
                "required": ["count"],
                "additionalProperties": False,
            },
            "template": "计数 {count}",
        }
    ],
}


def send(**fields: Any) -> None:
    print(json.dumps({"jsonrpc": "2.0", **fields}), flush=True)


def receive() -> dict[str, Any]:
    line = sys.stdin.buffer.readline(1024 * 1024 + 1)
    if not line.endswith(b"\n") or len(line) > 1024 * 1024:
        raise SystemExit(1)
    msg = json.loads(line)
    if msg["jsonrpc"] != "2.0":
        raise SystemExit(1)
    return msg


def main() -> None:
    init = receive()
    if init["method"] != "tenon.initialize" or init["params"]["protocol"] != "1.0":
        raise SystemExit(1)
    os.set_inheritable(init["params"]["pipe"]["fd"], False)
    send(id=init["id"], result={})
    send(id=1, method="tenon.ready", params={})
    while True:
        msg = receive()
        if "method" not in msg or "id" not in msg:
            continue
        if msg["method"] == "tenon.shutdown":
            send(id=msg["id"], result={})
            return
        p = msg["params"]
        if (
            msg["method"] == "tenon.invoke"
            and p["caller"]["module"] == "eupho.core.main"
            and p["caller"]["instance"]
            and p["service"] == "eupho.processor"
            and p["version"] == "2.0"
            and p["method"] == "describe"
            and p["arguments"] == {}
        ):
            send(id=msg["id"], result=DESCRIPTION)
        else:
            send(id=msg["id"], error={"code": -32602, "message": "invalid request"})


if __name__ == "__main__":
    main()
