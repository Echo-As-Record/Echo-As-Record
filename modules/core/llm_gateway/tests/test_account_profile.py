"""Account routing and rotation with private temp files and synthetic I/O only."""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

import httpx
import pytest
from ear_contracts import new_id
from ear_llm_gateway import CallRequest, Gateway, cli, create_app
from ear_llm_gateway.account_profile import (
    AccountProfileProvider,
    validate_account_model_base_url,
    validate_model_base_url,
)
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.models import GatewayError, ProviderFailure
from ear_llm_gateway.output_json import encode
from ear_storage_client import MemoryStorage
from ear_storage_client.remote_errors import AuthenticationError
from fastapi.testclient import TestClient

BASE_A = "https://first.example.invalid/v1"
BASE_B = "https://second.example.invalid:8443/gateway/v1"
KEY_A = "synthetic-alpha-key"
KEY_B = "synthetic-bravo-key"
CALLER_A = "a" * 43
CALLER_B = "b" * 43
MODEL_A = "example/alpha"
MODEL_B = "example/bravo"
SYNTHETIC_BODY = "synthetic-input-only"


@pytest.fixture(autouse=True)
def prohibit_network(monkeypatch: pytest.MonkeyPatch):
    def unexpected_network(*_args, **_kwargs):
        pytest.fail("test must not attempt real network I/O")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect", unexpected_network)
    monkeypatch.setattr(socket.socket, "connect_ex", unexpected_network)
    # Provider disables dependency logs for the dedicated process. Restore them here.
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)


def atomic_bytes(path: Path, data: bytes):
    replacement = path.with_suffix(".next")
    with os.fdopen(os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
        f.write(data)
    replacement.replace(path)


def set_profile(path: Path, **fields: object):
    atomic_bytes(
        path,
        encode({"base_url": BASE_A, "api_key": KEY_A, "model": MODEL_A, "revision": 1} | fields),
    )


def call(**changes: object) -> CallRequest:
    return CallRequest.model_validate(
        {
            "call_id": new_id(),
            "module": "extraction",
            "purpose": "synthetic_test",
            "root_feedback_id": "system",
            "depth": 0,
            "data": {"input": SYNTHETIC_BODY},
            "output_schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
            **changes,
        }
    )


class SyntheticStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def ok(answer: str = "synthetic-output") -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=SyntheticStream(
            encode(
                {
                    "id": "synthetic-reply",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "provider/synthetic",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": json.dumps({"answer": answer}),
                            },
                        }
                    ],
                }
            )
        ),
    )


@contextmanager
def account(
    path: Path, transport: httpx.MockTransport, *, caller_token: str = CALLER_A
) -> Iterator[Gateway]:
    store = MemoryStorage()

    def caller(token: str):
        if token != caller_token:
            raise AuthenticationError("synthetic-authentication-error")
        return nullcontext(store.client("extraction"))

    with closing(Journal(str(path.with_suffix(".sqlite3")))) as journal:
        yield Gateway(
            callers=caller,
            writer=store.client("llm_gateway"),
            provider=AccountProfileProvider(
                profile_file=path, approved_base_urls=[BASE_A, BASE_B], transport=transport
            ),
            journal=journal,
            aliases={"default": "default"},
            attempts=3,
        )


def test_account_routing_uses_bound_profile_and_storage_identity(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    sent = []

    def handler(request: httpx.Request):
        sent.append(request)
        return ok()

    pa, pb = tmp_path / "alpha.json", tmp_path / "bravo.json"
    set_profile(pa)
    set_profile(pb, base_url=BASE_B, api_key=KEY_B, model=MODEL_B)
    transport = httpx.MockTransport(handler)
    with account(pa, transport) as ga, account(pb, transport, caller_token=CALLER_B) as gb:
        qa = call(data={"base_url": BASE_B, "model": MODEL_B, "api_key": "synthetic-prompt"})
        qb = call()
        with TestClient(create_app(ga)) as client:
            denied = client.post(
                "/v1/complete",
                headers={"Authorization": "Bearer " + CALLER_B},
                json=qa.model_dump(mode="json"),
            )
        assert denied.status_code == 401 and denied.json() == {"code": "unauthenticated"}
        assert not sent
        with pytest.raises(GatewayError, match=r"^unknown_model_alias$"):
            ga.complete(CALLER_A, call(model=MODEL_B))
        assert not sent
        assert ga.complete(CALLER_A, qa)["output"] == {"answer": "synthetic-output"}
        assert gb.complete(CALLER_B, qb)["output"] == {"answer": "synthetic-output"}
        for gateway, own, other, model in ((ga, qa, qb, MODEL_A), (gb, qb, qa, MODEL_B)):
            record = gateway.writer.get_system_record(own.call_id)
            assert record is not None and record.payload["model"] == model
            assert gateway.writer.get_system_record(other.call_id) is None
            assert {"base_url", "api_key", "request_text", "response_text"}.isdisjoint(
                record.payload
            )
        assert len(sent) == 2
        assert [str(item.url) for item in sent] == [
            BASE_A + "/chat/completions",
            BASE_B + "/chat/completions",
        ]
        assert [item.headers["authorization"] for item in sent] == [
            "Bearer " + KEY_A,
            "Bearer " + KEY_B,
        ]
        assert [json.loads(item.content)["model"] for item in sent] == [MODEL_A, MODEL_B]
        assert KEY_A.encode() not in sent[0].content and KEY_B.encode() not in sent[1].content
        assert all(value not in caplog.text for value in (KEY_A, KEY_B, BASE_A, BASE_B))


def test_rotation_after_admission_keeps_url_key_model_and_audit_on_same_snapshot(
    tmp_path, monkeypatch
):
    path = tmp_path / "alpha.json"
    set_profile(path)
    seen = []

    def handler(request: httpx.Request):
        seen.append(
            (str(request.url), request.headers["authorization"], json.loads(request.content))
        )
        return ok()

    with account(path, httpx.MockTransport(handler)) as gateway:
        reserve = gateway.journal.reserve

        def rotate_on_reserve(*args, **kwargs):
            if not seen:
                set_profile(path, base_url=BASE_B, api_key=KEY_B, model=MODEL_B, revision=2)
            return reserve(*args, **kwargs)

        monkeypatch.setattr(gateway.journal, "reserve", rotate_on_reserve)
        first, second = call(), call()
        for request, expected in ((first, MODEL_A), (second, MODEL_B)):
            gateway.complete(CALLER_A, request)
            record = gateway.writer.get_system_record(request.call_id)
            assert record is not None and record.payload["model"] == expected
        assert [(url, auth, body["model"]) for url, auth, body in seen] == [
            (BASE_A + "/chat/completions", "Bearer " + KEY_A, MODEL_A),
            (BASE_B + "/chat/completions", "Bearer " + KEY_B, MODEL_B),
        ]
        path.unlink()
        with pytest.raises(GatewayError, match=r"^account_model_unavailable$"):
            gateway.complete(CALLER_A, call())
        assert len(seen) == 2


@pytest.mark.parametrize(
    "configuration",
    [
        "missing",
        "insecure",
        "symlink",
        "hardlink",
        "directory",
        "fifo",
        "oversized",
        "duplicate",
        "wrong_base",
        "wrong_path",
        "wrong_port",
        "bad_key",
        "key_in_model",
        "bad_model",
        "bad_revision",
        "extra",
        "incomplete",
    ],
)
def test_bad_profiles_fail_without_provider_or_audit(tmp_path, configuration):
    path = tmp_path / "alpha.json"
    if configuration == "insecure":
        set_profile(path)
        path.chmod(0o644)
    elif configuration in {"symlink", "hardlink"}:
        target = tmp_path / "another.json"
        set_profile(target)
        if configuration == "symlink":
            path.symlink_to(target)
        else:
            os.link(target, path)
    elif configuration == "fifo":
        os.mkfifo(path, 0o600)
    elif configuration == "directory":
        path.mkdir()
    elif configuration == "oversized":
        atomic_bytes(path, b"0" * (16 * 1024 + 1))
    elif configuration == "duplicate":
        atomic_bytes(path, b'{"api_key":"synthetic-a","api_key":"synthetic-b"}')
    elif configuration == "incomplete":
        atomic_bytes(path, b'{"revision":1}')
    elif configuration != "missing":
        fields = {
            "wrong_base": {"base_url": "https://other.example.invalid/v1"},
            "wrong_path": {"base_url": BASE_A + "/other"},
            "wrong_port": {"base_url": "https://first.example.invalid:8443/v1"},
            "bad_key": {"api_key": "synthetic\ntoken"},
            "key_in_model": {"model": "example/" + KEY_A},
            "bad_model": {"model": "invalid model"},
            "bad_revision": {"revision": True},
            "extra": {"account_override": "another"},
        }
        set_profile(path, **fields[configuration])

    def no_request(_request: httpx.Request):
        pytest.fail("configuration refusal must precede provider I/O")

    with account(path, httpx.MockTransport(no_request)) as gateway:
        request = call()
        with pytest.raises(GatewayError, match=r"^account_model_unavailable$") as exc:
            gateway.complete(CALLER_A, request)
        assert exc.value.status == 503 and exc.value.__context__ is None
        assert gateway.journal.get(request.call_id, request.module) is None
        assert gateway.writer.get_system_record(request.call_id) is None


@pytest.mark.parametrize(
    "base",
    [
        "http://first.example.invalid/v1",
        "https://127.0.0.1/v1",
        "https://[::1]/v1",
        "https://local/v1",
        "https://*.example.invalid/v1",
        "https://First.example.invalid/v1",
        "https://first.example.invalid./v1",
        "https://first.example.invalid:443/v1",
        "https://first.example.invalid/v1/",
        "https://first.example.invalid/v1/..",
        "https://first.example.invalid/v1%20",
        "https://first.example.invalid/v1?",
        "https://first.example.invalid/v1#",
        "https://name@first.example.invalid/v1",
        " https://first.example.invalid/v1",
        "https://first.example.invalid/v1\n",
    ],
)
def test_canonical_https_bases_only(base):
    with pytest.raises(ValueError, match=r"^invalid_model_base_url$"):
        validate_model_base_url(base)


@pytest.mark.parametrize("redirect", [False, True])
def test_account_transport_refuses_redirect_or_key_echo(tmp_path, monkeypatch, caplog, redirect):
    path = tmp_path / "alpha.json"
    set_profile(path)
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", "/synthetic-not-a-ca")
    caplog.set_level(logging.DEBUG)
    client = httpx.AsyncClient
    sent = []

    def assert_client_options(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", assert_client_options)

    def handler(request: httpx.Request):
        sent.append(str(request.url))
        if redirect:
            return httpx.Response(307, headers={"location": BASE_B, "x-untrusted": KEY_A})
        return ok("echo: " + KEY_A)

    with account(path, httpx.MockTransport(handler)) as gateway:
        request = call()
        with pytest.raises(GatewayError, match=r"^provider_outcome_unknown$") as exc:
            gateway.complete(CALLER_A, request)
        assert exc.value.status == 502
        assert sent == [BASE_A + "/chat/completions"]
        record = gateway.writer.get_system_record(request.call_id)
        assert record is not None and record.payload["status"] == "failed"
        assert all(
            value not in repr(record) + caplog.text for value in (KEY_A, BASE_A, SYNTHETIC_BODY)
        )


PUBLIC_BASE = "https://synthetic.example.org:8443/v1"
PUBLIC_NAME = "synthetic.example.org"


def test_public_policy_opt_in_static_save_and_explicit_exceptions(tmp_path):
    for base in [PUBLIC_BASE, BASE_A]:
        with pytest.raises(ValueError):
            validate_account_model_base_url(base, [])
    # The synthetic resolver and transport guards forbid all I/O here.
    assert validate_account_model_base_url(PUBLIC_BASE, [], allow_public_https=True) == PUBLIC_BASE
    approved_private = "https://inference.internal/v1"
    for flag in (False, True):
        assert (
            validate_account_model_base_url(
                approved_private, [approved_private], allow_public_https=flag
            )
            == approved_private
        )
    for bad in (
        approved_private,
        "https://service.local",
        "https://a.localhost",
        "https://[::1]",
        "https://127.0.0.1/v1",
        "http://external.example.org/v1",
        "https://x.home.arpa",
    ):
        with pytest.raises(ValueError):
            validate_account_model_base_url(bad, [], allow_public_https=True)
    with pytest.raises(ValueError):
        AccountProfileProvider(profile_file=tmp_path / "profile", approved_base_urls=[])


def _dns_answers(values, port):
    return [
        (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port, 0, 0))
        if ":" in ip
        else (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
        for ip in values
    ]


def test_public_mode_success_and_explicit_private_exception(tmp_path, monkeypatch):
    private = "https://synthetic.internal/v1"
    path = tmp_path / "profile"
    seen = []

    def dns(name, port, *_args):
        assert name == PUBLIC_NAME + "."
        return _dns_answers(["8.8.8.8"], port)

    def wire(req):
        seen.append((str(req.url), req.headers["Host"], req.headers["Authorization"]))
        return ok()

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    provider = AccountProfileProvider(
        profile_file=path,
        approved_base_urls=[private],
        allow_public_https=True,
        transport=httpx.MockTransport(wire),
    )
    for base, key in ((PUBLIC_BASE, KEY_A), (private, KEY_B)):
        set_profile(path, base_url=base, api_key=key)
        assert provider.prepare_call(call(), timeout=3).invoke().output == {
            "answer": "synthetic-output"
        }
    assert seen == [
        ("https://8.8.8.8:8443/v1/chat/completions", PUBLIC_NAME + ":8443", "Bearer " + KEY_A),
        (private + "/chat/completions", "synthetic.internal", "Bearer " + KEY_B),
    ]


@pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700:4700::1111"])
def test_public_send_pins_tcp_and_checks_original_tls_authority(tmp_path, monkeypatch, ip):
    # Use the real httpx/httpcore transport and its TLS options, replacing *only*
    # DNS and the TCP stream. This also catches a dependency ignoring SNI overrides.
    from httpcore._backends.auto import AutoBackend
    from httpcore._backends.mock import AsyncMockStream

    path = tmp_path / "profile"
    set_profile(path, base_url=PUBLIC_BASE)
    provider = AccountProfileProvider(
        profile_file=path, approved_base_urls=[], allow_public_https=True
    )
    dns, dials, names, writes = [], [], [], []

    def resolver(host, port, *args):
        dns.append((host, port))
        return _dns_answers([ip if len(dns) == 1 else "127.0.0.1"], port)

    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    monkeypatch.setenv("HTTPS_PROXY", "http://unused-proxy.internal:1234")
    monkeypatch.setenv("SSL_CERT_FILE", "/synthetic/not-an-ssl-file")

    class Stream(AsyncMockStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
            names.append(server_hostname)
            return self

        async def write(self, buffer, timeout=None):
            assert names == [PUBLIC_NAME]
            writes.append(buffer)

    async def dial(_self, host, port, **_kwargs):
        dials.append((host, port))
        return Stream(
            [
                b"HTTP/1.1 307 Redirect\r\nLocation: https://unused.internal/\r\n"
                b"Content-Length: 0\r\n\r\n"
            ]
        )

    monkeypatch.setattr(AutoBackend, "connect_tcp", dial)
    assert provider.describe() == (MODEL_A, 1)
    prepared = provider.prepare_call(call(), timeout=3)
    assert not dns and not dials
    # The 307 never results in a second request or forwarded key, even in public mode.
    with pytest.raises(ProviderFailure):
        prepared.invoke()
    assert dns == [(PUBLIC_NAME + ".", 8443)] and dials == [(ip, 8443)] and names == [PUBLIC_NAME]
    wire = b"".join(writes)
    assert b"Host: synthetic.example.org:8443\r\n" in wire
    assert ("Authorization: Bearer " + KEY_A).encode() in wire
    # Same profile, different invocation: the later non-public answer must stop
    # before TCP, not reuse a cached address / previously authorized connection.
    with pytest.raises(ProviderFailure):
        provider.prepare_call(call(), timeout=3).invoke()
    assert len(dns) == 2 and len(dials) == 1


@pytest.mark.parametrize(
    "addresses",
    [
        [],
        ["8.8.8.8", "127.0.0.1"],
        ["::1"],
        ["10.0.0.1"],
        ["169.254.169.254"],
        ["100.64.0.1"],
        ["224.0.0.1"],
        ["fe80::1%2"],
        ["fd00::1"],
        ["ff02::1"],
        ["::ffff:8.8.8.8"],
        ["64:ff9b::7f00:1"],
        ["2002:7f00:1::"],
        ["192.88.99.1"],
    ],
)
def test_public_dns_must_be_all_public_before_sending(tmp_path, monkeypatch, addresses):
    calls = []

    def resolve(host, port, *args):
        calls.append(host)
        return _dns_answers(addresses, port)

    def no_request(*args):
        pytest.fail("transport received private or mixed answer")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    path = tmp_path / "profile"
    set_profile(path, base_url=PUBLIC_BASE)
    provider = AccountProfileProvider(
        profile_file=path,
        approved_base_urls=[],
        allow_public_https=True,
        transport=httpx.MockTransport(no_request),
    )
    with pytest.raises(ProviderFailure):
        provider.prepare_call(call(), timeout=3).invoke()
    assert calls == [PUBLIC_NAME + "."]


def test_cli_passes_trusted_config_to_account_provider_without_legacy_factory(
    tmp_path, monkeypatch
):
    path = tmp_path / "alpha.json"
    captured = {}
    writer = MemoryStorage().client("llm_gateway")
    monkeypatch.setattr(writer, "close", lambda: None, raising=False)

    def gateway(**kwargs):
        captured.update(kwargs)
        return Gateway(**kwargs)

    def no_legacy_factory(*_args):
        pytest.fail("legacy provider must not be selected")

    monkeypatch.setenv("EAR_GATEWAY_STORAGE_TOKEN", "synthetic-storage-token")
    monkeypatch.setattr(cli, "RemoteStorageClient", lambda *_a, **_kw: writer)
    monkeypatch.setattr(cli.importlib, "import_module", no_legacy_factory)
    monkeypatch.setattr(cli, "Gateway", gateway)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ear-llm-gateway",
            "--storage-url",
            "http://storage.example.invalid",
            "--journal",
            str(tmp_path / "cli.sqlite3"),
            "--aliases",
            '{"default":"default"}',
            "--account-model-profile-file",
            str(path),
            "--approved-model-base-url",
            BASE_A,
        ],
    )
    cli.main()
    assert isinstance(captured["provider"], AccountProfileProvider)
    assert captured["aliases"] == {"default": "default"}
