#!/usr/bin/env python3
"""最小处理器：验证管道是否连通；不解析正文。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime import serve


def process(method, arguments, call):
    if method != "process":
        raise ValueError("unknown method")
    fragment = call("demo.input", "read", {"task_id": arguments["task_id"]})
    return {
        "items": [
            {
                "type": "conversation_size",
                "content": f"这个片段有 {len(fragment['messages'])} 条消息。",
                "started_at": fragment["started_at"],
                "ended_at": fragment["ended_at"],
                "evidence": "computed",
            }
        ]
    }


if __name__ == "__main__":
    serve(process)
