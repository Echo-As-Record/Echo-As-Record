"""Exercise the preview with disposable packages and real subprocess pipes."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import runtime

_PACKAGE = """
manifest_version = 1
[package]
namespace = "demo"
id = "example"
version = "0.1.0"
[[modules]]
id = "worker"
version = "0.2.0"
protocol = "1.0"
command = ["./main.py"]
[modules.provides]
"demo.task" = ["1.0"]
"""
_INPUT = """
[[modules.requires]]
service = "demo.input"
version = "1.0"
"""

# Independent wire peer: don't let a matching mistake on both sides of serve() pass.
_WIRE = """
import json, sys, time
from pathlib import Path
from uuid import UUID

def read():
    return json.loads(sys.stdin.buffer.readline())

def send(number, **body):
    print(json.dumps(dict(jsonrpc="2.0", id=number, **body)), flush=True)

init = read()
assert init["method"] == "tenon.initialize"
context = init["params"]
assert context["module"] == {"id": "demo.example.worker", "version": "0.2.0"}
assert UUID(context["instance"]).version == 4
assert Path(context["resources"]["package"]) == Path.cwd()
send(init["id"], result={})
"""
_READY = """
send(1, method="tenon.ready", params={})
assert read() == {"jsonrpc": "2.0", "id": 1, "result": {}}
"""
_INVOKE = """
invoke = read()
assert invoke["method"] == "tenon.invoke" and invoke["params"]["service"] == "demo.task"
assert invoke["params"]["version"] == "1.0" and invoke["params"]["timeout_ms"] > 0
send(invoke["id"], result={"done": True})
"""
_SHUTDOWN = """
stop = read()
assert stop["method"] == "tenon.shutdown"
send(stop["id"], result={})
"""


class PreviewTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def package(self, code: str, manifest: str = _PACKAGE) -> None:
        (self.root / "package.toml").write_text(manifest, encoding="utf-8")
        (self.root / "main.py").write_text(textwrap.dedent(code), encoding="utf-8")

    def helper(self, code: str, manifest: str) -> None:
        preview = Path(runtime.__file__).resolve().parent
        self.package(
            f"import sys\nsys.path.insert(0, {str(preview)!r})\nimport runtime\n"
            + textwrap.dedent(code)
            + "\nruntime.serve(handler)\n",
            manifest,
        )

    def invoke(self, services: dict, *, timeout: float = 5.0, text: str = "示例🎶") -> dict:
        return runtime.run_module(
            self.root, "demo.task", "run", {"text": text}, services, timeout=timeout
        )

    def test_helper_dispatch_and_optional_dependency(self) -> None:
        self.helper(
            """
            def handler(method, args, call):
                assert method == 'run'
                try:
                    call('demo.absent', 'read', {})
                except ValueError as exc:
                    assert 'unbound' in str(exc)
                else:
                    raise AssertionError('unexpected binding')
                first = call('demo.input', 'read', args)
                return call('demo.other', 'save', first)
        """,
            _PACKAGE
            + _INPUT
            + _INPUT.replace("input", "other")
            + _INPUT.replace("input", "absent")
            + "optional = true\n",
        )
        first = Mock(return_value={"value": 5})
        second = Mock(return_value={"saved": True})
        self.assertEqual(self.invoke({"demo.input": first, "demo.other": second}), {"saved": True})
        first.assert_called_once_with("read", {"text": "示例🎶"})
        second.assert_called_once_with("save", {"value": 5})

    def test_helper_attaches_invoke_id_to_each_nested_call(self) -> None:
        # Stand in for the host: success alone cannot distinguish an unmarked root call.
        self.helper(
            """
            def handler(method, args, call):
                call('demo.input', 'read', {})
                return call('demo.input', 'read', {})
            """,
            _PACKAGE + _INPUT,
        )
        dep = {"service": "demo.input", "bindings": [{"id": "b1"}]}
        init = {"protocol": "1.0", "dependencies": [dep]}
        invoke = {"method": "run", "arguments": {}, "timeout_ms": 5000}
        frames = [
            {"id": 1, "method": "tenon.initialize", "params": init},
            {"id": 1, "result": {}},
            {"id": 47, "method": "tenon.invoke", "params": invoke},
            {"id": 2, "result": {}},
            {"id": 3, "result": {"ok": True}},
            {"id": 48, "method": "tenon.shutdown", "params": {}},
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", **f}) + "\n" for f in frames)
        child = subprocess.run(
            [sys.executable, "main.py"],
            cwd=self.root,
            input=wire.encode(),
            capture_output=True,
            timeout=5,
            check=True,
        )
        _, _, first, second, reply, _ = map(json.loads, child.stdout.splitlines())
        for number, call in enumerate((first, second), 2):
            self.assertEqual((call["method"], call["id"]), ("tenon.call", number))
            self.assertEqual(call["params"].get("parent_id"), 47)
        self.assertEqual((reply["id"], reply["result"]), (47, {"ok": True}))

    def test_reverse_call_before_ready_and_invalid_binding(self) -> None:
        self.package(
            _WIRE
            + """
assert len(context["dependencies"]) == 1
binding = context["dependencies"][0]["bindings"][0]["id"]
for i, extra in enumerate([{"binding":"unknown"}, {"service":"demo.other"}, {}], 2):
    params = {"binding":binding,"method":"read","arguments":{}, **extra}
    send(i, method="tenon.call", params=params)
    reply = read()
    assert reply["id"] == i
    if extra:
        assert reply["error"]["code"] == -32002
    else:
        assert reply["result"] == {"value":1}
"""
            + _READY
            + _INVOKE
            + _SHUTDOWN,
            _PACKAGE + _INPUT,
        )
        read, other = Mock(return_value={"value": 1}), Mock()
        self.assertEqual(self.invoke({"demo.input": read, "demo.other": other}), {"done": True})
        read.assert_called_once_with("read", {})
        other.assert_not_called()

    def test_rejection_can_be_caught_or_forwarded(self) -> None:
        self.helper(
            """
            def handler(method, args, call):
                try:
                    call('demo.input', 'load', args)
                except ValueError as exc:
                    raise ValueError('module refused: ' + str(exc)) from exc
        """,
            _PACKAGE + _INPUT,
        )
        callback = Mock(side_effect=ValueError("bad input"))
        with self.assertRaisesRegex(runtime.PreviewError, "module refused: bad input"):
            self.invoke({"demo.input": callback})
        callback.assert_called_once()

    def test_invalid_packages_are_not_started(self) -> None:
        for manifest in (
            "malformed",
            _PACKAGE + "[[modules]]\n",
            _PACKAGE.replace('"demo.task"', '"demo.wrong"'),
            _PACKAGE.replace("worker", "Worker"),
            _PACKAGE.replace("example", "bad__name"),
            _PACKAGE.replace("worker", "a" * 65),
            _PACKAGE + '"demo.extra.service" = ["1.0"]\n',
            _PACKAGE + _INPUT.replace("demo.input", "input") + "optional = true\n",
            _PACKAGE.replace('["1.0"]', '["1.1"]'),
            _PACKAGE.replace("./main.py", "python"),
            _PACKAGE.replace("./main.py", "../main.py"),
            _PACKAGE + _INPUT,
            _PACKAGE + _INPUT.replace("1.0", "2.0") + "optional = true\n",
            _PACKAGE + _INPUT + 'optional = "true"\n',
            _PACKAGE + (_INPUT + "optional = true\n") * 2,
        ):
            with self.subTest(manifest=manifest), patch("subprocess.Popen") as start:
                self.package("", manifest)
                with self.assertRaises(runtime.PreviewError):
                    self.invoke({})
                start.assert_not_called()

    @unittest.skipUnless(os.name == "posix" and " " not in sys.executable, "POSIX shebang")
    def test_explicit_executable_and_literal_argument(self) -> None:
        self.package("", _PACKAGE.replace('["./main.py"]', '["./worker", "$HOME; echo 1"]'))
        worker = self.root / "worker"
        worker.write_text(
            f"#!{sys.executable}\n"
            + _WIRE
            + 'assert sys.argv[1] == "$HOME; echo 1"\n'
            + _READY
            + _INVOKE
            + _SHUTDOWN,
            encoding="utf-8",
        )
        worker.chmod(0o700)
        self.assertEqual(self.invoke({}), {"done": True})

    def test_bad_outbound_frame(self) -> None:
        self.package(_WIRE + _READY + _INVOKE + _SHUTDOWN)
        with self.assertRaisesRegex(runtime.PreviewError, "outgoing frame"):
            self.invoke({}, text="x" * 1024**2)

    def test_broken_protocol(self) -> None:
        for code, reason in (
            ('print("log")', "Expecting value"),
            ('print("{", end="")', "truncated"),
            ('print("x" * 1024**2, end="!")', "incoming frame"),
            (_WIRE + "send(1, result={})", "ready"),
            (_WIRE + _READY + "read(); send(4, result={})", "response id"),
            (_WIRE + _READY + "read(); send(2, result={}, error={})", "invalid response"),
            (_WIRE + _READY + "read(); send(2, result=[])", "object result"),
            (_WIRE + _READY + _INVOKE + _SHUTDOWN + "sys.exit(3)", "status 3"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(runtime.PreviewError, reason):
                self.package(code)
                self.invoke({})

    def test_stderr_is_drained_and_tail_reported(self) -> None:
        self.package('import sys\nsys.stderr.write("x" * 300000 + "diagnostic")')
        with self.assertRaisesRegex(runtime.PreviewError, "stderr: .*diagnostic") as caught:
            self.invoke({})
        self.assertLess(len(str(caught.exception)), 4500)

    def test_timeout_reaps_during_write_read_and_exit(self) -> None:
        start = subprocess.Popen
        children = []

        def track(*args, **kwargs):
            process = start(*args, **kwargs)
            children.append(process)
            return process

        for phase, prefix in [
            ("write", _WIRE + _READY),
            ("read", _WIRE),
            ("shutdown", _WIRE + _READY + _INVOKE),
            ("exit", _WIRE + _READY + _INVOKE + _SHUTDOWN),
        ]:
            with self.subTest(phase=phase), patch("subprocess.Popen", side_effect=track):
                self.package(prefix + "time.sleep(4)")
                before = time.monotonic()
                with self.assertRaisesRegex(runtime.PreviewError, "timeout"):
                    self.invoke({}, timeout=0.5, text="a" * 850000 if phase == "write" else "")
                self.assertLess(time.monotonic() - before, 2.5)
                self.assertIsNotNone(children[-1].returncode)
