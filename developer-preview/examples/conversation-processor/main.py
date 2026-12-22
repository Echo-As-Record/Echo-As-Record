#!/usr/bin/env python3
"""只改 extract.py 就可以替换提取逻辑。"""

import sys
from pathlib import Path

from extract import extract

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from runtime import serve


def process(method, arguments, call):
    if method != "process":
        raise ValueError("unknown method")
    fragment = call("demo.input", "read", {"task_id": arguments["task_id"]})
    return {"items": extract(fragment)}


if __name__ == "__main__":
    serve(process)
