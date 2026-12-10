"""Fixed Unix provider port; only synthetic profile bytes / mock upstream HTTP."""

import json
import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from ear_contracts import new_id
from ear_llm_gateway import CallRequest, ProviderFailure
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.models import GatewayError
from ear_llm_gateway.provider_port import REQUEST_BYTES, SocketProvider, port_key


@pytest.mark.parametrize(
    "doc,enabled",
    [
        ({"version": 1, "approved_base_urls": []}, False),
        ({"version": 2, "approved_base_urls": [], "allow_public_https": False}, False),
        ({"version": 2, "approved_base_urls": [], "allow_public_https": True}, True),
        ({"version": 1, "approved_base_urls": [], "allow_public_https": True}, None),
        ({"version": 2, "approved_base_urls": [], "allow_public_https": "true"}, None),
        ({"version": 2, "approved_base_urls": []}, None),
        ({"version": 2, "approved_base_urls": ["*"], "allow_public_https": True}, None),
        ({"version": True, "approved_base_urls": []}, None),
    ],
)
def test_site_policy_is_explicit(tmp_path, monkeypatch, doc, enabled):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from deploy.portable.model_policy import policy

    config = tmp_path / "policy.json"
    config.write_text(json.dumps(doc))
    config.chmod(0o600)
    if enabled is None:
        with pytest.raises(ValueError):
            policy(config)
    else:
        assert policy(config).enabled is enabled


class Body(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield json.dumps(
            {
                "id": "fixture",
                "model": "fixture",
                "object": "chat.completion",
                "created": 1,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"answer":"ok"}'},
                    }
                ],
            }
        ).encode()


@pytest.mark.parametrize("public", [False, True], ids=["approved", "public"])
def test_private_model_port_no_fallback_no_replay(monkeypatch, public):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from provision_accounts import Lane, Plan

    from deploy.portable import model_policy

    def fixture_dns(host, port, *_args, **_kwargs):
        assert public and (host, port) == ("fixture.example.org.", 443)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port))
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fixture_dns)
    sends = []

    def upstream(request):
        sends.append(request)
        if len(sends) > 1:
            raise httpx.ReadTimeout("fixture: unknown")
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Body())

    monkeypatch.setattr(
        model_policy,
        "AccountProfileProvider",
        lambda **kw: AccountProfileProvider(**kw, transport=httpx.MockTransport(upstream)),
    )
    with TemporaryDirectory(prefix="ear-model-") as temp:
        root = Path(temp)
        config = root / "model-policy.json"
        assert not model_policy.policy(config).enabled
        base = "https://fixture.example.org/v1"
        doc = (
            {"version": 2, "approved_base_urls": [], "allow_public_https": True}
            if public
            else {"version": 1, "approved_base_urls": [base]}
        )
        config.write_text(json.dumps(doc))
        config.chmod(0o600)
        access = model_policy.policy(config)
        assert access.enabled and access.allow_public_https is public
        model_dir = root / "model-profile"
        model_dir.mkdir(mode=0o700)
        profile = model_dir / "profile.json"
        lane = Lane(plan=Plan.model_construct(pg_password="synthetic-socket-secret"), root=root)
        with model_policy.serve_account_provider(lane, access) as endpoint:
            key = port_key(lane.plan.pg_password)
            bound = SocketProvider(endpoint, key)
            with pytest.raises(GatewayError):
                bound.describe()

            def set_profile(revision, url=base):
                profile.write_text(
                    json.dumps(
                        {
                            "model": "test-model",
                            "base_url": url,
                            "revision": revision,
                            "api_key": "synthetic-credential",
                        }
                    )
                )
                profile.chmod(0o600)

            set_profile(1)
            assert bound.describe() == ("test-model", 1) and not sends
            with pytest.raises(GatewayError):
                SocketProvider(endpoint, port_key("other-account")).describe()
            # Unknown op/URL, wrong peer proof and oversized payload must not dispatch.
            with pytest.raises((ValueError, OSError)):
                bound._exchange({"op": "describe", "url": base}, 1)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
                stream.settimeout(2)
                stream.connect(str(endpoint))
                stream.sendall(key + (REQUEST_BYTES + 1).to_bytes(4, "big"))
                assert not stream.recv(1)
            call = CallRequest(
                call_id=new_id(),
                run_id=new_id(),
                module="extraction",
                purpose="generation",
                root_feedback_id=new_id(),
                depth=0,
                data={"fixture": "only"},
                output_schema={
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "required": ["answer"],
                    "additionalProperties": False,
                },
            )
            with pytest.raises(GatewayError):
                bound.prepare_call(
                    call.model_copy(update={"root_feedback_id": "system"}), timeout=2
                )
            frozen = bound.prepare_call(call, timeout=2)
            set_profile(2)
            with pytest.raises(ProviderFailure):
                frozen.invoke()
            assert not sends
            prepared = bound.prepare_call(call, timeout=2)
            assert prepared.invoke().output == {"answer": "ok"} and len(sends) == 1
            assert sends[0].url.path == "/v1/chat/completions"
            assert sends[0].url.host == ("93.184.215.14" if public else "fixture.example.org")
            assert sends[0].headers["host"] == "fixture.example.org"
            assert sends[0].headers["authorization"] == "Bearer synthetic-credential"
            with pytest.raises(ProviderFailure) as unknown:
                bound.prepare_call(
                    call.model_copy(update={"call_id": new_id()}), timeout=2
                ).invoke()
            assert not unknown.value.safe_to_retry and len(sends) == 2
            set_profile(
                3, "https://127.0.0.1/v1" if public else "https://unapproved.example.invalid/v1"
            )
            with pytest.raises(GatewayError):
                bound.describe()
            assert len(sends) == 2
