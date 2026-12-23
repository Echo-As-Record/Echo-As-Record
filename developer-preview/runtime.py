"""Single-call Tenon draft subset for trusted local examples, not a sandbox or SDK."""

import json
import math
import re
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from threading import Thread
from typing import IO
from uuid import uuid4

_FRAME = 1024 * 1024  # UTF-8 bytes including LF
_VERSION = "1.0"
_Service = Callable[[str, dict], dict]
_Call = Callable[[str, str, dict], dict]


class PreviewError(RuntimeError):
    """Invalid package, module failure or failed preview invocation."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise PreviewError(message)


def _identifier(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 64
        and re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", value) is not None
    )


def _service_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    parts = value.split(".")
    return len(parts) == 2 and all(map(_identifier, parts))


def _prepare(
    root: Path, service: str, services: dict[str, _Service]
) -> tuple[list[str], dict, dict]:
    with (root / "package.toml").open("rb") as file:
        manifest = tomllib.load(file)
    _require(
        type(manifest.get("manifest_version")) is int and manifest["manifest_version"] == 1,
        "expected manifest_version = 1",
    )
    modules = manifest.get("modules", [])
    _require(isinstance(modules, list) and len(modules) == 1, "expected exactly one module")
    package, module = manifest.get("package", {}), modules[0]
    _require(isinstance(package, dict) and isinstance(module, dict), "invalid package or module")
    parts = [package.get("namespace", ""), package.get("id", ""), module.get("id", "")]
    _require(all(map(_identifier, parts)), "invalid namespace, package or module id")
    for item in (package, module):
        _require(isinstance(item.get("version"), str) and bool(item["version"]), "missing version")
    _require(module.get("protocol") == _VERSION, "expected protocol 1.0")
    provides = module.get("provides")
    _require(
        isinstance(provides, dict)
        and service in provides
        and all(
            _service_id(name) and versions == [_VERSION] for name, versions in provides.items()
        ),
        f"expected provides for {service} and only 1.0 services",
    )

    command = module.get("command", [])
    _require(
        isinstance(command, list) and bool(command) and all(isinstance(a, str) for a in command),
        "expected command array",
    )
    program = (root / command[0]).resolve()
    _require(
        command[0].startswith("./")
        and program.is_relative_to(root)
        and program.is_file()
        and program.suffix.lower() not in {".cmd", ".bat"},
        "expected package-local ./command",
    )
    command[0] = str(program)
    if program.suffix.lower() == ".py":
        command.insert(0, sys.executable)

    requires = module.get("requires", [])
    _require(isinstance(requires, list), "expected modules.requires array")
    dependencies = []
    bindings = {}
    seen = set()
    for dependency in requires:
        _require(isinstance(dependency, dict), "invalid requires entry")
        name, optional = dependency.get("service"), dependency.get("optional", False)
        _require(
            _service_id(name)
            and name not in seen
            and dependency.get("version") == _VERSION
            and isinstance(optional, bool),
            f"invalid or duplicate requires: {name} (expected version 1.0)",
        )
        seen.add(name)
        candidates = []
        if name in services:
            _require(callable(services[name]), f"not callable: {name}")
            key = f"b{len(bindings) + 1}"
            bindings[key] = (name, services[name])
            candidates.append({"id": key, "provider": "preview.host.services", "version": _VERSION})
        elif not optional:
            raise PreviewError(f"missing required service: {name}")
        dependencies.append(
            {"service": name, "version": _VERSION, "revision": 1, "bindings": candidates}
        )
    context = {
        "protocol": _VERSION,
        "module": {"id": ".".join(parts), "version": module["version"]},
        "instance": str(uuid4()),
        "config": {},
        "resources": {"package": str(root)},
        "dependencies": dependencies,
    }
    return command, context, bindings


def _request(number: int, name: str, **params: object) -> dict:
    return {"id": number, "method": f"tenon.{name}", "params": params}


def _send(stream: IO[bytes], message: dict) -> None:
    frame = (
        json.dumps(
            {"jsonrpc": "2.0", **message},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    _require(len(frame) <= _FRAME, "outgoing frame exceeds 1 MiB")
    stream.write(frame)
    stream.flush()


def _invalid_constant(value: str) -> None:
    raise PreviewError(f"invalid JSON constant: {value}")


def _read(stream: IO[bytes]) -> dict:
    line = stream.readline(_FRAME + 1)
    _require(len(line) <= _FRAME, "incoming frame exceeds 1 MiB")
    _require(line.endswith(b"\n"), "unexpected EOF or truncated frame")
    message = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
    _require(
        isinstance(message, dict) and message.get("jsonrpc") == "2.0", "invalid JSON-RPC frame"
    )
    number = message.get("id")
    _require(type(number) is int and 1 <= number < 2**53, "invalid request id")
    if "method" in message:
        _require(
            isinstance(message["method"], str)
            and isinstance(message.get("params"), dict)
            and "result" not in message
            and "error" not in message,
            "invalid request",
        )
    else:
        _require(
            ("result" in message) != ("error" in message) and "params" not in message,
            "invalid response",
        )
        if "error" in message:
            error = message["error"]
            _require(
                isinstance(error, dict)
                and type(error.get("code")) is int
                and isinstance(error.get("message"), str),
                "invalid error response",
            )
        else:
            _require(isinstance(message["result"], dict), "expected object result")
    return message


def _result(message: dict, number: int) -> dict:
    _require(
        "method" not in message and message["id"] == number, "unexpected response id or method"
    )
    if "error" in message:
        raise ValueError(message["error"]["message"])
    return message["result"]


def _reply(request: dict, callback: _Service) -> dict:
    number, params = request["id"], request["params"]
    method, args = params.get("method"), params.get("arguments")
    _require(isinstance(method, str) and bool(method) and isinstance(args, dict), "invalid call")
    try:
        result = callback(method, args)
    except ValueError as exc:
        return {
            "id": number,
            "error": {"code": -32020, "message": str(exc), "data": {"type": "preview.rejected"}},
        }
    _require(isinstance(result, dict), "callback must return an object")
    return {"id": number, "result": result}


def _remaining_ms(deadline: float) -> int:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("preview timeout")
    return max(1, int(remaining * 1000))


def _exchange(
    reader: IO[bytes],
    writer: IO[bytes],
    context: dict,
    bindings: dict,
    invocation: dict,
    deadline: float,
) -> dict:
    seen = set()

    def receive() -> dict:
        while True:
            message = _read(reader)
            if "method" not in message:
                return message
            number, params = message["id"], message["params"]
            _require(number not in seen, "duplicate module request id")
            seen.add(number)
            if message["method"] != "tenon.call":
                return message
            _remaining_ms(deadline)  # Never start another callback after expiry.
            key = params.get("binding")
            target = bindings.get(key) if isinstance(key, str) else None
            if target is None or params.get("service", target[0]) != target[0]:
                _send(
                    writer, {"id": number, "error": {"code": -32002, "message": "invalid binding"}}
                )
            else:
                _send(writer, _reply(message, target[1]))

    _send(writer, _request(1, "initialize", **context))
    _result(receive(), 1)
    ready = receive()
    _require(ready.get("method") == "tenon.ready", "expected tenon.ready")
    _send(writer, {"id": ready["id"], "result": {}})
    _send(writer, _request(2, "invoke", **invocation, timeout_ms=_remaining_ms(deadline)))
    response = receive()
    _require(
        "method" not in response and response["id"] == 2, "expected tenon.invoke response id 2"
    )
    _send(writer, _request(3, "shutdown", reason="disabled", timeout_ms=_remaining_ms(deadline)))
    _result(_read(reader), 3)
    return response


def _run(
    command: list[str], root: Path, context: dict, bindings: dict, invocation: dict, timeout: float
) -> dict:
    # A single deadline covers blocked writes, reads, callbacks, pipe close and process exit.
    # Only the I/O worker closes its pipes: close() on a busy buffered pipe can itself block.
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(
        command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    result: Future[dict] = Future()
    diagnostics = bytearray()

    def communicate() -> None:
        assert process.stdout and process.stdin
        try:
            with process.stdout, process.stdin:
                reply = _exchange(
                    process.stdout, process.stdin, context, bindings, invocation, deadline
                )
        except Exception as exc:
            result.set_exception(exc)
        else:
            result.set_result(reply)

    def drain() -> None:
        assert process.stderr
        with process.stderr:
            while chunk := process.stderr.read(4096):
                diagnostics.extend(chunk)
                del diagnostics[:-4096]

    stderr = Thread(target=drain, daemon=True)
    worker = Thread(target=communicate, daemon=True)
    try:
        try:
            stderr.start()
            worker.start()
            reply = result.result(timeout=deadline - time.monotonic())
            status = process.wait(timeout=deadline - time.monotonic())
            _require(status == 0, f"module exited with status {status}")
            return _result(reply, 2)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if stderr.ident is not None:
                stderr.join(0.1)
    except Exception as exc:
        detail = diagnostics.decode(errors="replace").strip()
        reason = (
            "preview timeout"
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            else str(exc)
        )
        raise PreviewError(reason + (f"; stderr: {detail}" if detail else "")) from exc


def run_module(
    package: Path,
    service: str,
    method: str,
    arguments: dict,
    services: dict[str, _Service],
    *,
    timeout: float = 5.0,
) -> dict:
    """Start one trusted module, invoke once, shut down and reap. Never retries."""
    try:
        _require(math.isfinite(timeout) and timeout > 0, "expected positive finite timeout")
        _require(
            isinstance(method, str) and bool(method) and isinstance(arguments, dict),
            "expected method and object arguments",
        )
        root = package.resolve()
        command, context, bindings = _prepare(root, service, services)
        invocation = {
            "service": service,
            "version": _VERSION,
            "method": method,
            "arguments": arguments,
            "caller": {"module": "preview.host.driver", "instance": str(uuid4())},
        }
        return _run(command, root, context, bindings, invocation, timeout)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        if isinstance(exc, PreviewError):
            raise
        raise PreviewError(str(exc)) from exc


def serve(handler: Callable[[str, dict, _Call], dict]) -> None:
    """Python example entry point. Raise ValueError for a business rejection."""
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    initialize = _read(reader)
    _require(
        initialize.get("method") == "tenon.initialize"
        and initialize["params"].get("protocol") == _VERSION,
        "expected tenon.initialize 1.0",
    )
    bindings = {
        dep["service"]: dep["bindings"][0]["id"]
        for dep in initialize["params"]["dependencies"]
        if dep["bindings"]
    }
    _send(writer, {"id": initialize["id"], "result": {}})
    _send(writer, _request(1, "ready"))
    _result(_read(reader), 1)
    invoke = _read(reader)
    _require(invoke.get("method") == "tenon.invoke", "expected tenon.invoke")
    deadline = time.monotonic() + invoke["params"]["timeout_ms"] / 1000
    number = 1

    def call(service_id: str, method: str, args: dict) -> dict:
        nonlocal number
        if service_id not in bindings:
            raise ValueError(f"unbound service: {service_id}")
        number += 1
        _send(
            writer,
            _request(
                number,
                "call",
                binding=bindings[service_id],
                parent_id=invoke["id"],
                method=method,
                arguments=args,
                timeout_ms=_remaining_ms(deadline),
            ),
        )
        return _result(_read(reader), number)

    _send(writer, _reply(invoke, lambda method, args: handler(method, args, call)))
    shutdown = _read(reader)
    _require(shutdown.get("method") == "tenon.shutdown", "expected tenon.shutdown")
    _send(writer, {"id": shutdown["id"], "result": {}})
