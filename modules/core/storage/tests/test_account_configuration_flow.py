"""Account settings over loopback API/Gateway/Storage and disposable PostgreSQL.

Run with EAR_RUN_POSTGRES_TESTS=1. The test composes each gateway explicitly;
only its upstream model HTTP transport is mocked. Recording stops at the spool.
"""

from __future__ import annotations

import io
import json
import logging
import secrets
import socket
import wave
from collections.abc import Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import new_id
from ear_llm_gateway import CallRequest, Gateway
from ear_llm_gateway import create_app as gateway_app
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.journal import Journal
from ear_storage import AuthOperator, StorageService, migrate
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app as storage_app
from ear_storage_client.remote import RemoteStorageClient

from .conftest import TestDsn
from .test_account_event_isolation import _database
from .test_api_gateway_integration import loopback

pytestmark = pytest.mark.postgres
MODEL = "/v1/settings/account-model"
CONTROL = "/v1/settings/module-controls/recording_upload"
UPLOAD = "/v1/recording-uploads"
ALPHA = ("https://alpha.example.invalid/v1", "fixture/alpha", "synthetic-alpha-key")
BRAVO = ("https://bravo.example.invalid:8443/models/v1", "fixture/bravo", "synthetic-bravo-key")
ROTATED = ("https://next.example.invalid/v1", "fixture/alpha-next", "synthetic-alpha-next-key")
APPROVED = tuple(profile[0] for profile in (ALPHA, BRAVO, ROTATED))
INPUT = {"text": "Same synthetic input for both accounts"}
OUTPUT = {"answer": "Synthetic response"}


@dataclass(frozen=True)
class Lane:
    subject: str
    dsn: TestDsn
    storage_url: str
    profile: Path
    spool: Path
    api_token: str = field(repr=False)
    api_storage_token: str = field(repr=False)

    def settings(self, origin: str) -> dict:
        return {
            "public_origin": origin,
            "storage_url": self.storage_url,
            "recording_intake_root": self.spool,
            "recording_intake_owner": self.subject,
            "bindings": [
                {
                    "subject": self.subject,
                    "role": "user",
                    "token": self.api_token,
                    "storage_token": self.api_storage_token,
                }
            ],
        }

    def headers(self, api: httpx.Client) -> dict[str, str]:
        return {
            "Authorization": "Bearer " + self.api_token,
            "Origin": str(api.base_url).rstrip("/"),
        }


def _issue(dsn: TestDsn, role: str) -> str:
    policy = core_identity_policies()[role]
    return AuthOperator(dsn).issue_principal(policy.module, read_types=policy.reads).token


@pytest.fixture
def account_api(
    postgres_server: TestDsn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[httpx.Client, tuple[Lane, Lane]]]:
    getaddrinfo = socket.getaddrinfo

    def loopback_resolution(host, *args, **kwargs):
        if host not in ("127.0.0.1", b"127.0.0.1"):
            pytest.fail("account flow attempted non-loopback DNS resolution")
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", loopback_resolution)
    # The direct model adapter adjusts these loggers process-wide.
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)

    with ExitStack() as stack:

        def provision(subject: str) -> Lane:
            dsn = stack.enter_context(_database(postgres_server))
            migrate(dsn)
            assert bootstrap_core(dsn)
            url = stack.enter_context(loopback(storage_app(StorageService(dsn))))
            profile_dir = tmp_path / f"profile-{subject}"
            profile_dir.mkdir(mode=0o700)
            spool = tmp_path / f"spool-{subject}"
            RecordingIntake(spool).arm_new_uploads()
            return Lane(
                subject,
                dsn,
                url,
                profile_dir / "model.json",
                spool,
                secrets.token_urlsafe(32),
                _issue(dsn, "api_user"),
            )

        lanes = provision("alpha"), provision("bravo")
        controls = tmp_path / "module-settings"
        controls.mkdir(mode=0o700)

        def app_for_origin(origin: str):
            return create_multiuser_app(
                MultiuserSettings.model_validate(
                    {
                        "mode": "production",
                        "accounts": [lane.settings(origin) for lane in lanes],
                        "account_model_profile_files": {
                            lane.subject: lane.profile for lane in lanes
                        },
                        "approved_model_base_urls": APPROVED,
                        "account_module_settings_directory": controls,
                    }
                )
            )

        origin = stack.enter_context(loopback(app_for_origin=app_for_origin))
        api = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=10))
        yield api, lanes


def _gateway(stack: ExitStack, lane: Lane, transport: httpx.MockTransport):
    writer = stack.enter_context(
        RemoteStorageClient(_issue(lane.dsn, "llm_gateway"), lane.storage_url, module="llm_gateway")
    )
    journal = stack.enter_context(closing(Journal(str(lane.profile.parent / "gateway.sqlite3"))))
    engine = Gateway(
        callers=lambda token: RemoteStorageClient(token, lane.storage_url),
        writer=writer,
        provider=AccountProfileProvider(
            profile_file=lane.profile, approved_base_urls=APPROVED, transport=transport
        ),
        journal=journal,
        aliases={"default": "default"},
    )
    origin = stack.enter_context(loopback(gateway_app(engine)))
    http = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=10))
    return http, writer, _issue(lane.dsn, "extraction")


def _call_input() -> dict:
    return CallRequest(
        call_id=new_id(),
        module="extraction",
        purpose="synthetic_account_configuration",
        root_feedback_id="system",
        depth=0,
        data=INPUT,
        output_schema={
            "type": "object",
            "properties": {"answer": {"type": "string"}},
            "required": ["answer"],
            "additionalProperties": False,
        },
    ).model_dump(mode="json")


def _complete(http: httpx.Client, caller: str, payload: dict) -> httpx.Response:
    return http.post("/v1/complete", headers={"Authorization": "Bearer " + caller}, json=payload)


def _assert_public_profile(
    response: httpx.Response, revision: int, profile: tuple[str, str, str] | None = None
) -> None:
    for _, _, key in (ALPHA, BRAVO, ROTATED):
        assert key not in response.text and key not in str(response.headers)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "revision": revision,
        "configured": profile is not None,
        "base_url": profile[0] if profile else None,
        "model": profile[1] if profile else None,
        "has_api_key": profile is not None,
        "approved_base_urls": list(APPROVED),
    }


def _put_profile(api: httpx.Client, lane: Lane, profile: tuple[str, str, str], expected: int):
    base, model, key = profile
    return api.put(
        MODEL,
        headers=lane.headers(api),
        json={"expected_revision": expected, "base_url": base, "model": model, "api_key": key},
    )


def test_api_profiles_route_and_reload_per_account(account_api):
    api, (alpha, bravo) = account_api
    sent: list[httpx.Request] = []

    def model_http(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        body = {
            "id": "synthetic-completion",
            "object": "chat.completion",
            "created": 1,
            "model": "fixture/provider-echo",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(OUTPUT)},
                }
            ],
        }
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=httpx.ByteStream(json.dumps(body).encode()),
        )

    transport = httpx.MockTransport(model_http)
    with ExitStack() as stack:
        a, a_audit, a_caller = _gateway(stack, alpha, transport)
        b, b_audit, b_caller = _gateway(stack, bravo, transport)
        first = _call_input()
        for lane, client, caller, profile in (
            (alpha, a, a_caller, ALPHA),
            (bravo, b, b_caller, BRAVO),
        ):
            _assert_public_profile(api.get(MODEL, headers=lane.headers(api)), 1)
            unavailable = _complete(client, caller, first)
            assert unavailable.status_code == 503
            assert unavailable.json() == {"code": "account_model_unavailable"}
            _assert_public_profile(_put_profile(api, lane, profile, expected=1), 2, profile)
            _assert_public_profile(api.get(MODEL, headers=lane.headers(api)), 2, profile)
        for client, foreign_caller in ((a, b_caller), (b, a_caller)):
            denied = _complete(client, foreign_caller, first)
            assert denied.status_code == 401 and denied.json() == {"code": "unauthenticated"}
        assert not sent

        def complete_both(payload: dict, alpha_model: str) -> None:
            # Reuse the whole request, even the ID. Both journals and databases
            # must accept their own call and persist their own resolved model.
            for client, caller, audit, model in (
                (a, a_caller, a_audit, alpha_model),
                (b, b_caller, b_audit, BRAVO[1]),
            ):
                result = _complete(client, caller, payload)
                assert result.status_code == 200, result.text
                assert result.json()["output"] == OUTPUT
                record = audit.get_system_record(payload["call_id"])
                assert record is not None and record.data_type == "llm_call"
                assert (record.payload["status"], record.payload["model"]) == ("success", model)

        complete_both(first, ALPHA[1])
        _assert_public_profile(_put_profile(api, alpha, ROTATED, expected=2), 3, ROTATED)
        _assert_public_profile(api.get(MODEL, headers=alpha.headers(api)), 3, ROTATED)
        _assert_public_profile(api.get(MODEL, headers=bravo.headers(api)), 2, BRAVO)
        assert len(sent) == 2  # The settings update itself does not call the model.
        complete_both(_call_input(), ROTATED[1])

    assert len(sent) == 4
    for request, (base, model, key) in zip(sent, (ALPHA, BRAVO, ROTATED, BRAVO), strict=True):
        assert (request.method, str(request.url)) == ("POST", base + "/chat/completions")
        assert request.headers.get_list("authorization") == ["Bearer " + key]
        body = json.loads(request.content)
        assert body["model"] == model
        assert json.loads(body["messages"][-1]["content"])["data"] == INPUT


def test_recording_preference_gates_only_its_own_upload_lane(account_api):
    api, (alpha, bravo) = account_api
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * 8000)

    def upload(lane: Lane) -> httpx.Response:
        return api.post(
            UPLOAD,
            headers={
                **lane.headers(api),
                "Content-Type": "audio/wav",
                "X-Recording-Started-At": "2026-01-01T00:00:00Z",
            },
            content=audio.getvalue(),
        )

    def state(lane: Lane, enabled: bool, revision: int) -> None:
        reply = api.get(CONTROL, headers=lane.headers(api))
        assert reply.status_code == 200, reply.text
        row = reply.json()
        assert (row["scope"], row["revision"]) == ("account", revision)
        assert row["enabled"] is enabled and row["effective_enabled"] is enabled
        assert row["ready"] is False and row["readiness"] == "runtime_not_ready"

    def toggle(lane: Lane, enabled: bool, expected: int) -> None:
        reply = api.put(
            CONTROL,
            headers=lane.headers(api),
            json={"enabled": enabled, "expected_revision": expected},
        )
        assert reply.status_code == 200, reply.text
        state(lane, enabled, expected + 1)

    def blocked(lane: Lane) -> None:
        reply = upload(lane)
        assert reply.status_code == 503 and reply.json() == {"code": "recording_upload_disabled"}

    for lane in (alpha, bravo):
        state(lane, False, 1)
        blocked(lane)
    toggle(alpha, True, 1)
    state(bravo, False, 1)
    blocked(bravo)
    accepted = upload(alpha)
    assert accepted.status_code == 202 and accepted.json()["state"] == "queued"
    receipt = f"{UPLOAD}/{accepted.json()['id']}"
    assert api.get(receipt, headers=bravo.headers(api)).status_code == 404

    toggle(bravo, True, 1)
    toggle(alpha, False, 2)
    blocked(alpha)
    state(bravo, True, 2)
    accepted = upload(bravo)
    assert accepted.status_code == 202 and accepted.json()["state"] == "queued"
    prior = api.get(receipt, headers=alpha.headers(api))
    assert prior.status_code == 200 and prior.json()["state"] == "queued"
    assert api.get(receipt, headers=bravo.headers(api)).status_code == 404
