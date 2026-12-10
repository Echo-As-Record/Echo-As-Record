from __future__ import annotations

import json
import traceback
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, TypedDict

import httpx
import pytest
from ear_module_sdk import (
    ModuleContext,
    ModuleTaskClient,
    ModuleTaskCompletionUnknown,
    ModuleTaskError,
    TaskSettings,
)
from ear_module_sdk.managed_materials import ManagedMaterialConsumer

URL = "http://ear-api:8086"
HOST = "preview.example.invalid:8443"
TOKEN = "t" * 43
CLAIM_ID = "a1" * 32
REQUEST_ID = "ac14336e-42da-4cb5-be3f-96409f211c51"
CLAIM = "/v1/module-tasks/claim"
COMPLETE = "/v1/module-tasks/complete"


class CallerOptions(TypedDict):
    interaction_caller_url: str
    interaction_caller_token: str
    interaction_caller_host: str


OPTIONS: CallerOptions = {
    "interaction_caller_url": URL,
    "interaction_caller_token": TOKEN,
    "interaction_caller_host": HOST,
}


def claim() -> dict[str, Any]:
    return {
        "request_id": REQUEST_ID,
        "claim_id": CLAIM_ID,
        "payload": {"text": "example"},
        "settings": {"revision": 2, "values": {"locale": "en"}},
    }


class Stream(httpx.SyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks
        self.closed = False
        self.reads = 0

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    def close(self) -> None:
        self.closed = True


def response(value: Any) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Stream(json.dumps(value).encode())
    )


class Transport(httpx.MockTransport):
    closed = False

    def close(self) -> None:
        self.closed = True


def install(
    monkeypatch: pytest.MonkeyPatch, handle: Callable[[httpx.Request], httpx.Response]
) -> tuple[list[Transport], list[httpx.Request]]:
    transports: list[Transport] = []
    requests: list[httpx.Request] = []

    def dispatch(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url == URL + request.url.path
        assert (request.method, request.url.path) in {
            ("POST", CLAIM),
            ("POST", COMPLETE),
            ("GET", "/v1/module-tasks/settings"),
        }
        assert request.headers.get_list("Host") == [HOST]
        assert request.headers.get_list("Authorization") == [f"Bearer {TOKEN}"]
        assert request.headers["Content-Type"] == "application/json"
        assert request.headers["Accept-Encoding"] == "identity"
        assert "origin" not in request.headers and "cookie" not in request.headers
        assert request.extensions["timeout"] == {
            "connect": 3.0,
            "read": 5.0,
            "write": 5.0,
            "pool": 2.0,
        }
        return handle(request)

    def factory(*, retries: int, trust_env: bool) -> Transport:
        assert retries == 0 and trust_env is False
        transports.append(Transport(dispatch))
        return transports[-1]

    monkeypatch.setattr(httpx, "HTTPTransport", factory)
    return transports, requests


def assert_redacted(exc: BaseException) -> None:
    details = "".join(traceback.format_exception(exc)) + repr(exc)
    for secret in (TOKEN, CLAIM_ID, "SECRET_INPUT"):
        assert secret not in details
    assert exc.__cause__ is None and exc.__context__ is None


def test_managed_settings_use_bound_identity_only(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = {"admin": {"revision": 1, "values": {}}, "user": claim()["settings"]}
    _, requests = install(monkeypatch, lambda _: response(settings))
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        assert ctx.tasks.task_settings() == TaskSettings.from_claim(settings)
    assert [(r.method, r.url.path, r.content) for r in requests] == [
        ("GET", "/v1/module-tasks/settings", b"")
    ]


def test_managed_material_uses_task_routes_and_one_use_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket = {"proof": "opaque"}
    receipt = {"id": REQUEST_ID, "claim_token": "r" * 43}
    calls = []

    def dispatch(_transport, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        calls.append((request.method, request.url.path, json.loads(request.read())))
        if request.url.path == COMPLETE:
            return response({"state": "dispatched"})
        return response(
            {
                "job": {
                    **receipt,
                    "source": "sample",
                    "material": {
                        "kind": "text",
                        "version": 1,
                        "material_id": "sample",
                        "captured_at": "2000-01-01T00:00:00Z",
                        "media_type": "text/plain",
                    },
                    "payload_base64": "YWJj",
                    "settings": {"admin": {}, "user": {}},
                }
            }
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", dispatch)
    contents = []
    with ManagedMaterialConsumer(
        "https://api.example.invalid", caller_token=TOKEN, module_id="sample"
    ) as client:
        assert (
            client.run_once(lambda _, stream: contents.append(stream.read()), ticket=ticket)
            == "done"
        )
    assert contents == [b"abc"]
    assert calls == [("POST", CLAIM, {"ticket": ticket}), ("POST", COMPLETE, receipt)]


def test_task_only_success_and_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"request_id": REQUEST_ID, "state": "succeeded", "result": {"summary": "résumé"}}
    calls = 0

    def handle_request(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if request.url.path == CLAIM:
            assert json.loads(request.content) == {}
            return response(claim() if calls == 1 else None)
        assert json.loads(request.content) == {
            "request_id": REQUEST_ID,
            "claim_id": CLAIM_ID,
            "result": expected["result"],
        }
        return response(expected)

    def handler(request_id: str, payload: dict, settings: dict) -> dict:
        assert calls == 1
        assert request_id == REQUEST_ID and payload == claim()["payload"]
        assert settings == {"revision": 2, "values": {"locale": "en"}}
        return {"summary": "résumé"}

    transports, requests = install(monkeypatch, handle_request)
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        tasks = ctx.tasks
        assert isinstance(tasks, ModuleTaskClient)
        assert ctx.interactions is None and ctx.models is None
        assert not requests and TOKEN not in repr(tasks)
        with pytest.raises(RuntimeError, match="Storage is not configured"):
            _ = ctx.storage
        assert tasks.run_once(handler) == expected
        assert tasks.run_once(handler) is None
        with pytest.raises(ValueError, match="handler must be callable"):
            tasks.run_once(None)  # type: ignore[arg-type]
    assert len(transports) == 1 and transports[0].closed
    with pytest.raises(ModuleTaskError, match="module_caller_closed"):
        tasks.run_once(handler)
    assert [request.url.path for request in requests] == [CLAIM, COMPLETE, CLAIM]


@pytest.mark.parametrize(
    "overrides",
    [
        {"interaction_caller_url": None},
        {"interaction_caller_token": None},
        {"interaction_caller_host": None},
        {"interaction_caller_url": f"http://{TOKEN}@ear-api:8086"},
        {"interaction_caller_url": f"{URL}/other"},
        {"interaction_caller_url": f"{URL}?"},
        {"interaction_caller_url": f"{URL}#"},
        {"interaction_caller_url": "http://ear-api:0"},
        {"interaction_caller_host": "https://preview.example.invalid"},
        {"interaction_caller_host": "[bad]:8086"},
        {"interaction_caller_host": "preview.example.invalid:"},
        {"interaction_caller_host": "preview.example.invalid:65536"},
        {"interaction_caller_host": f"{HOST}\r\nAuthorization: Bearer {TOKEN}"},
        {"interaction_caller_token": TOKEN + "\n"},
        {"interaction_caller_token": "SECRET_INPUT"},
    ],
)
def test_invalid_configuration_is_rejected_before_network(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    transports, _requests = install(monkeypatch, lambda _: pytest.fail("unexpected network"))
    options: dict[str, Any] = {**OPTIONS, **overrides}
    with pytest.raises(ValueError) as caught:
        ModuleContext.connect("sample", **options)
    assert_redacted(caught.value)
    assert not transports


def test_context_ignores_caller_environment_and_closes_on_setup_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    transports, _requests = install(monkeypatch, lambda _: pytest.fail("unexpected network"))
    monkeypatch.setenv("EAR_INTERACTION_CALLER_URL", URL)
    monkeypatch.setenv("EAR_INTERACTION_CALLER_TOKEN", TOKEN)
    monkeypatch.setenv("EAR_INTERACTION_CALLER_HOST", HOST)
    ready = tmp_path.resolve() / "sample"
    ready.mkdir()
    with ModuleContext.connect("sample", runtime_directory=ready) as ctx:
        assert ctx.tasks is None
    assert not transports
    with pytest.raises(ValueError, match="runtime_directory"):
        ModuleContext.connect("sample", runtime_directory=ready / "sample", **OPTIONS)
    assert len(transports) == 1 and transports[0].closed


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        claim() | {"account_id": "other"},
        claim() | {"request_id": "SECRET_INPUT"},
        claim() | {"request_id": REQUEST_ID.upper()},
        claim() | {"claim_id": CLAIM_ID.upper()},
        claim() | {"payload": []},
        claim() | {"payload": {"bad": 2**53}},
        claim() | {"payload": {"bad": "\ud800"}},
        claim() | {"payload": {"bad": "a" * 16384}},
        claim() | {"payload": {"bad": "界" * 5500}},
        claim() | {"settings": {"revision": True, "values": {}}},
        claim() | {"settings": {"revision": 0, "values": {}}},
        claim() | {"settings": {"revision": 2**53, "values": {}}},
        claim() | {"settings": {"revision": 1, "values": [], "extra": 0}},
        claim() | {"settings": {"revision": 1, "values": []}},
        claim() | {"settings": {"revision": 1, "values": {"bad": "a" * 65536}}},
    ],
    ids=[
        "array",
        "empty",
        "extra",
        "bad_uuid",
        "uppercase_uuid",
        "uppercase_claim",
        "bad_payload",
        "integer_overflow",
        "invalid_unicode",
        "oversized_payload",
        "oversized_utf8_payload",
        "bool_revision",
        "zero_revision",
        "revision_overflow",
        "extra_settings",
        "bad_values",
        "oversized_settings",
    ],
)
def test_invalid_claim_never_runs_handler(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    _transports, requests = install(monkeypatch, lambda _: response(value))
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        with pytest.raises(ModuleTaskError, match="module_caller_invalid_response") as caught:
            ctx.tasks.run_once(lambda *_: pytest.fail("unexpected execution"))
    assert len(requests) == 1
    assert_redacted(caught.value)


@pytest.mark.parametrize(
    ("headers", "chunks", "reads"),
    [
        ({"content-type": "text/plain"}, (b"null",), 0),
        ({"content-encoding": "gzip"}, (b"null",), 0),
        ({"content-length": "999999"}, (b"null",), 0),
        ({"content-length": "4, 4"}, (b"null",), 0),
        ({"content-length": "5"}, (b"null",), 1),
        ({}, (b" " * 65536, b" " * 32768, b"null"), 2),
        ({}, (b"\xffSECRET_INPUT",), 1),
        ({}, (b"\xff\xfen\x00u\x00l\x00l\x00",), 1),
        ({}, (b'{"SECRET_INPUT":0,"SECRET_INPUT":1}',), 1),
        ({}, (b"NaN",), 1),
        ({}, (b"[" * 2000 + b"0" + b"]" * 2000,), 1),
        ({}, (b"null null",), 1),
    ],
)
def test_streaming_response_is_bounded_and_rejects_malformed_json(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], chunks: tuple[bytes, ...], reads: int
) -> None:
    stream = Stream(*chunks)
    reply = httpx.Response(
        200, headers={"content-type": "application/json"} | headers, stream=stream
    )
    install(monkeypatch, lambda _: reply)
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        with pytest.raises(ModuleTaskError, match="module_caller_invalid_response") as caught:
            ctx.tasks.run_once(lambda *_: pytest.fail("unexpected execution"))
    assert stream.closed and stream.reads == reads
    assert_redacted(caught.value)


def test_lost_claim_response_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"{TOKEN} {CLAIM_ID} SECRET_INPUT", request=request)

    _transports, requests = install(monkeypatch, handle)
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        with pytest.raises(ModuleTaskError, match="module_caller_transport_error") as caught:
            ctx.tasks.run_once(lambda *_: pytest.fail("no validated claim"))
    assert_redacted(caught.value)
    assert [r.url.path for r in requests] == [CLAIM]


@pytest.mark.parametrize("phase", [CLAIM, COMPLETE])
@pytest.mark.parametrize("status", [307, 401, 409, 503])
def test_non_200_is_closed_unread_and_never_retried(
    monkeypatch: pytest.MonkeyPatch, phase: str, status: int
) -> None:
    stream = Stream(f"{TOKEN}:{CLAIM_ID}:SECRET_INPUT".encode())
    reply = httpx.Response(status, headers={"location": "https://elsewhere.invalid"}, stream=stream)
    _transports, requests = install(
        monkeypatch, lambda request: reply if request.url.path == phase else response(claim())
    )
    executed = []

    def handler(*_args) -> dict:
        executed.append(True)
        return {}

    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        error = ModuleTaskError if phase == CLAIM else ModuleTaskCompletionUnknown
        with pytest.raises(error) as caught:
            ctx.tasks.run_once(handler)
    assert type(caught.value) is error and caught.value.status_code == status
    assert_redacted(caught.value)
    assert stream.closed and stream.reads == 0
    assert [r.url.path for r in requests] == ([CLAIM] if phase == CLAIM else [CLAIM, COMPLETE])
    assert len(executed) == int(phase == COMPLETE)


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        {1: "bad key"},
        {"n": float("nan")},
        {"x": "x" * 16384},
        {"accidental_echo": TOKEN},
        {CLAIM_ID: "accidental echo"},
    ],
)
def test_invalid_handler_result_completes_as_blocked(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    expected = {"request_id": REQUEST_ID, "state": "blocked"}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == CLAIM:
            return response(claim())
        assert json.loads(request.content) == {
            "request_id": REQUEST_ID,
            "claim_id": CLAIM_ID,
            "result": None,
        }
        return response(expected)

    install(monkeypatch, handle)
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        assert ctx.tasks.run_once(lambda *_: result) == expected


@pytest.mark.parametrize(
    "bad_reply", ["timeout", "too_large", "wrong_id", "changed_result", "null", "extra"]
)
def test_handler_failure_or_success_is_not_reexecuted_on_unconfirmed_completion(
    monkeypatch: pytest.MonkeyPatch, bad_reply: str
) -> None:
    executed = []

    def handler(request_id: str, *_args) -> dict:
        executed.append(request_id)
        if bad_reply == "timeout":
            raise RuntimeError(f"{TOKEN} {CLAIM_ID} SECRET_INPUT")
        return {"handled": True}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == CLAIM:
            return response(claim())
        assert json.loads(request.content) == {
            "request_id": REQUEST_ID,
            "claim_id": CLAIM_ID,
            "result": None if bad_reply == "timeout" else {"handled": True},
        }
        if bad_reply == "timeout":
            raise httpx.ReadTimeout(f"{TOKEN} {CLAIM_ID} SECRET_INPUT", request=request)
        data = {"request_id": REQUEST_ID, "state": "succeeded", "result": {"handled": True}}
        return response(
            {
                "too_large": data | {"result": {"handled": "x" * 18000}},
                "wrong_id": data | {"request_id": "3c0fb73a-12e2-4781-826c-24d50d18b3dc"},
                "changed_result": data | {"result": {"handled": 1}},
                "null": None,
                "extra": data | {"claim_id": CLAIM_ID},
            }[bad_reply]
        )

    _transports, requests = install(monkeypatch, handle)
    with ModuleContext.connect("sample", **OPTIONS) as ctx:
        assert ctx.tasks is not None
        with pytest.raises(ModuleTaskCompletionUnknown, match="completion_unknown") as caught:
            ctx.tasks.run_once(handler)
    assert caught.value.request_id == REQUEST_ID
    assert_redacted(caught.value)
    assert [r.url.path for r in requests] == [CLAIM, COMPLETE]
    assert executed == [REQUEST_ID]


def test_actual_loopback_transport_uses_fixed_host_and_ignores_proxy_and_cookies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = []
    result = {"request_id": REQUEST_ID, "state": "succeeded", "result": {}}

    class API(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(
                (self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"])))
            )
            data = json.dumps(claim() if self.path == CLAIM else result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Set-Cookie", "unexpected=1; Path=/")
            self.end_headers()
            self.wfile.write(data)

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    with HTTPServer(("127.0.0.1", 0), API) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            options = OPTIONS.copy()
            options["interaction_caller_url"] = f"http://127.0.0.1:{server.server_port}/"
            with ModuleContext.connect("sample", **options) as ctx:
                assert ctx.tasks is not None
                assert ctx.tasks.run_once(lambda *_: {}) == result
        finally:
            server.shutdown()
            thread.join(timeout=2)
    assert [path for path, *_ in requests] == [CLAIM, COMPLETE]
    for _, headers, _ in requests:
        assert headers.get_all("Host") == [HOST]
        assert headers.get_all("Authorization") == [f"Bearer {TOKEN}"]
        assert headers["Origin"] is None and headers["Cookie"] is None
    assert json.loads(requests[0][2]) == {}
    assert json.loads(requests[1][2]) == {
        "request_id": REQUEST_ID,
        "claim_id": CLAIM_ID,
        "result": {},
    }
