"""Tenon 实进程测试对端。只支持固定合成样本、单次 inspect 和顺序回调。"""

import json
import sys
from pathlib import Path

import runtime as rpc

reader, writer = sys.stdin.buffer, sys.stdout.buffer


def provide(service, method, args):
    if service == "demo.records" and method == "list" and not args:
        return {"items": json.loads(Path("basic.records.json").read_bytes())}
    meta = json.loads(Path("basic.metadata.json").read_bytes())
    if service == "demo.metadata" and method == "list" and not args:
        return {"items": [meta]}
    if service == "demo.content" and method == "read" and args == {"raw_data_id": meta["id"]}:
        return {"text": Path("basic.json").read_text(encoding="utf-8")}
    raise ValueError("invalid query")


def reply(msg):
    params = msg["params"]
    if params["caller"]["module"] != "demo.reader.main":
        raise ValueError("unexpected caller")
    return rpc._reply(msg, lambda method, args: provide(params["service"], method, args))


def inspect(ctx):
    (dep,) = ctx["dependencies"]
    (binding,) = dep["bindings"]
    raw_id = json.loads(Path("basic.metadata.json").read_bytes())["id"]
    call = rpc._request(
        2,
        "call",
        binding=binding["id"],
        method="inspect",
        arguments={"raw_data_id": raw_id},
        timeout_ms=4000,
    )
    rpc._send(writer, call)
    result = rpc._result(rpc._read(reader), 2)
    data = Path(ctx["resources"]["data"])
    tmp = data / "result.tmp"
    tmp.write_text(json.dumps(result), encoding="utf-8")
    tmp.replace(data / "result.json")


def main():
    init = rpc._read(reader)
    ctx = init["params"]
    if init["method"] != "tenon.initialize" or ctx["protocol"] != "1.0":
        raise ValueError("unexpected protocol")
    rpc._send(writer, {"id": init["id"], "result": {}})
    rpc._send(writer, rpc._request(1, "ready"))
    rpc._result(rpc._read(reader), 1)
    if sys.argv[1] == "driver":
        inspect(ctx)
    while True:
        msg = rpc._read(reader)
        if msg["method"] == "tenon.shutdown":
            rpc._send(writer, {"id": msg["id"], "result": {}})
            return
        if sys.argv[1] != "source" or msg["method"] != "tenon.invoke":
            raise ValueError("unexpected method")
        rpc._send(writer, reply(msg))


if __name__ == "__main__":
    main()
