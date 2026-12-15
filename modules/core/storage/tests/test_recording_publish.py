"""Recording intake's dedicated token is an atomic publish capability, not an adapter role."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from typing import Any, cast

import httpx
import pytest
from ear_adapter.config import AdapterConfig
from ear_adapter.convert import AmbientEvent, SpeakerResult
from ear_adapter.ear_api import AudioChunk, Embedding, SpeechSegment
from ear_adapter.native_pipeline import ASRResult
from ear_adapter.recording_intake import RecordingJob
from ear_adapter.recording_worker import NativeRecordingPreparation
from ear_contracts import new_id
from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION, deterministic_id
from ear_contracts.sequential import NewSequentialRecord
from ear_recording_contracts.native_audio import RecordingPhase, stage_request_id
from ear_storage import AuthOperator, PostgresStorage, StorageService, bootstrap, migrate
from ear_storage.auth import Principal
from ear_storage.core_deployment import core_mvp_registry
from ear_storage.http import create_app_from_dsn
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayConfig
from ear_storage.schema import connection
from ear_storage_client import (
    AppendRaw,
    AssertTypeRevision,
    Context,
    MarkProcessed,
    PermissionDenied,
    Query,
)
from ear_storage_client.consumer_wire import RegisterConsumer
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_raw, make_sequential
from ear_storage_client.wire import decode_request, encode_request, encode_result, fingerprint
from fastapi.testclient import TestClient
from psycopg import sql

from .test_http import TestTransport

BASE = NATIVE_ADAPTER_VERSION
PROFILE = "synthetic-1"
VERSION = f"{BASE}+{PROFILE}"
START = "2026-01-01T00:00:00Z"


class Provider:
    def __init__(self, *, silence: bool = False):
        self.silence = silence

    def asr(self, audio, capture):
        if self.silence:
            return ASRResult("complete")
        start = datetime.fromisoformat(START) + timedelta(seconds=1)
        end = start + timedelta(seconds=1)
        return ASRResult(
            "complete",
            (
                AudioChunk(
                    audio_chunk_id="chunk", started_at=start, ended_at=end, model_version="x"
                ),
            ),
            (
                SpeechSegment(
                    speech_segment_id="segment",
                    audio_chunk_id="chunk",
                    started_at=start,
                    ended_at=end,
                    original_text="synthetic sentence",
                    diarization_scope_id="scope",
                    local_speaker_id="s1",
                    overlap=False,
                    model_version="x",
                ),
            ),
        )

    def speakers(self, audio, capture, asr):
        return (
            SpeakerResult(
                "resolution",
                "scope",
                "s1",
                ("segment",),
                Embedding(model_version="y", shape=(2,), dtype="float32", values=[1.0, 0.0]),
            ),
        )

    def ambient(self, audio, capture):
        if self.silence:
            return ()
        return (AmbientEvent("event", capture.started_at, capture.ended_at, "bird", "demo", "z"),)


def packet(
    *,
    version=VERSION,
    silence=False,
    media_type="audio/wav",
    channel="demo:A",
    capture=None,
    path=None,
):
    capture = new_id() if capture is None else capture
    sha = "a" * 64
    suffix = ".wav" if media_type == "audio/wav" else ".m4a"
    job = RecordingJob(
        capture,
        START,
        None,
        media_type,
        path if path is not None else f"blobs/{sha}{suffix}",
        sha,
        32044,
        1,
        object(),
        collection_channel_id=channel,
    )
    prepare = NativeRecordingPreparation(
        Provider(silence=silence),
        AdapterConfig(channel="recording_intake", adapter_version=version),
        duration=lambda *_: timedelta(seconds=3),
    )
    ops, context = decode_request(cast(str, prepare(job, BytesIO())["native_batch"]))
    return capture, tuple(cast(AppendRaw, op) for op in ops), context


def payload(op, **change):
    return AppendRaw(op.record.model_copy(update={"payload": {**op.record.payload, **change}}))


def raw_change(op, **change):
    return AppendRaw(op.record.model_copy(update=change))


@pytest.fixture
def principal():
    return Principal(new_id(), "adapter", frozenset(), frozenset())


def test_scoped_publication_binds_one_task_placement_for_the_entire_packet(principal):
    policy = RecordingPublishPolicy(principal.id, PROFILE, task_placement=True)
    exact = RecordingPublishPolicy(principal.id, PROFILE)
    with pytest.raises(ValueError):
        RecordingPublishPolicy(principal.id, task_placement=True)
    for suffix in (".g1.a1.cuda-cpu-cpu", ".g2147483647.a2.cpu-cpu-cpu"):
        capture, ops, ctx = packet(version=VERSION + suffix)
        policy.authorize_batch(principal, ops, ctx, capture)
        with pytest.raises(PermissionDenied):
            exact.authorize_batch(principal, ops, ctx, capture)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(replace(principal, id=new_id()), ops, ctx, capture)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(
                principal,
                (
                    *ops[:-1],
                    raw_change(ops[-1], preprocessor_version="0.1.0+synthetic-1.g7.a2.cpu-cpu-cpu"),
                ),
                ctx,
                capture,
            )
    for suffix in (
        "",
        ".g0.a1.cpu-cpu-cpu",
        ".g1.a1.cpu-cuda-cpu",
        ".g2.a2147483648.cpu-cpu-cpu",
        "x.g1.a1.cpu-cpu-cpu",
        ".g1.a1.cpu-cpu-cpu.x",
    ):
        capture, ops, ctx = packet(version=VERSION + suffix)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, ops, ctx, capture)


def test_config_and_silent_or_full_native_packet(principal):
    policy = RecordingPublishPolicy.from_env({"EAR_RECORDING_PUBLISH_PRINCIPAL_ID": principal.id})
    assert not RecordingPublishPolicy.from_env({}).scoped(principal)
    capture, ops, ctx = packet(version=BASE, silence=True, media_type="audio/mp4")
    assert len(ops) == 1
    policy.authorize_batch(principal, ops, ctx, capture)
    capture, ops, ctx = packet()
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(principal, ops, ctx, capture)
    profile = RecordingPublishPolicy.from_env(
        {
            "EAR_RECORDING_PUBLISH_PRINCIPAL_ID": principal.id,
            "EAR_RECORDING_PUBLISH_PROFILE": PROFILE,
        }
    )
    profile.authorize_batch(principal, ops, ctx, capture)
    profile.authorize_batch(principal, ops[::-1], ctx, capture)
    for env in (
        {"EAR_RECORDING_PUBLISH_PRINCIPAL_ID": "not-an-id"},
        {"EAR_RECORDING_PUBLISH_PROFILE": PROFILE},
        {"EAR_RECORDING_PUBLISH_PRINCIPAL_ID": principal.id, "EAR_RECORDING_PUBLISH_PROFILE": "+x"},
    ):
        with pytest.raises(ValueError):
            RecordingPublishPolicy.from_env(env)
    for other in (
        replace(principal, id=new_id()),
        replace(principal, module="api"),
        replace(principal, admin=True),
        replace(principal, read_types=frozenset({"audio_ref"})),
        replace(principal, subscribe_types=frozenset({"audio_ref"})),
    ):
        with pytest.raises(PermissionDenied):
            profile.authorize_batch(other, ops, ctx, capture)


def test_channel_namespaces_all_ids_and_links_and_yields_default_text(principal):
    capture, first, ctx = packet()
    _, retry, _ = packet(capture=capture)
    _, second, _ = packet(capture=capture, channel="demo:B")
    assert retry == first
    assert {op.record.id for op in first}.isdisjoint(op.record.id for op in second)
    policy = RecordingPublishPolicy(principal.id, PROFILE)
    for channel, packet_ops in (("demo:A", first), ("demo:B", second)):
        policy.authorize_batch(principal, packet_ops, ctx, capture)
        audio, speaker, voice, transcript, ambient = (op.record for op in packet_ops)
        assert transcript.payload["audio_ref_id"] == audio.id
        assert transcript.payload["local_speaker_id"] == speaker.id
        assert voice.payload["transcript_segment_ids"] == [transcript.id]
        assert isinstance(transcript, NewSequentialRecord) and isinstance(
            ambient, NewSequentialRecord
        )
        assert transcript.display_text == "【说话人 s1】synthetic sentence"
        assert ambient.display_text == "检测到环境声：bird。"
        for op in packet_ops:
            row = op.record
            assert isinstance(row, NewSequentialRecord)
            assert row.collection_channel_id == channel
            assert row.preprocessor_id == "recording"
            assert row.preprocessor_version == VERSION.split("/", 1)[1]
            assert row.display_text.strip()
            assert not {"source", "adapter_version"}.intersection(row.model_dump())
    with pytest.raises(ValueError):
        packet(channel="recording_intake")


def test_split_stage_admission_requires_the_exact_confirmed_anchor(principal):
    version = f"{VERSION}.g1.a1.cpu-cpu-cpu"
    capture, ops, ctx = packet(version=version)
    marker, *derived = ops
    audio = marker.record
    assert isinstance(audio, NewSequentialRecord)
    policy = RecordingPublishPolicy(principal.id, PROFILE, task_placement=True)
    policy.authorize_batch(principal, [marker], ctx, capture)

    def anchor(audio_id):
        assert audio_id == audio.id
        return audio

    phases: tuple[RecordingPhase, ...] = ("speech", "ambient")
    for phase, records in zip(phases, (derived[:-1], derived[-1:]), strict=True):
        key = stage_request_id(audio.event_start, audio.id, phase)
        policy.authorize_batch(principal, records, ctx, key, read_anchor=anchor)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, records, ctx, new_id(), read_anchor=anchor)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, records, ctx, key, read_anchor=lambda _: None)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, derived, ctx, key, read_anchor=anchor)


LOCAL = "local-" + "7" * 64
PHONE = "phone:" + "1" * 32
DESKTOP = "desktop:desktop_" + "2" * 32
MATERIAL_ID = "01234567-89ab-4cde-8012-3456789abcde"
MATERIAL = f"materials/{MATERIAL_ID}/content.m4a"


@pytest.mark.parametrize("source,media", [(PHONE, "audio/mp4"), (DESKTOP, "audio/wav")])
def test_material_anchor_from_intake_and_separate_stages(tmp_path, principal, source, media):
    from ear_adapter.material_processing import enqueue_audio, reference_reader
    from ear_adapter.recording_intake import SPLIT_SETTINGS_KEY, RecordingIntake
    from ear_contracts.source_material import Material
    from ear_materials import Inbox, Policy, Route

    root = tmp_path / "materials"
    root.mkdir(mode=0o700)
    inbox = Inbox(root)
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    with intake.worker() as worker:
        worker.enable_split_processors(recover=True)
    audio = b"RIFFxxxxWAVE" if media == "audio/wav" else b"\x00\x00\x00\x10ftypM4A xxxxsynthetic"
    material = Material(
        kind="recording_audio", version=1, material_id="demo", captured_at=START, media_type=media
    )
    route = Route(
        source=source, kind=material.kind, versions=(1,), target="speech", max_bytes=len(audio)
    )
    rid = inbox.accept(source, material, BytesIO(audio), Policy([route])).id
    assert (
        inbox.deliver_once(
            "speech",
            lambda job, stream: enqueue_audio(
                intake, job, stream, processor_settings={}, reference=True
            ),
        )
        == "dispatched"
    )
    policy = RecordingPublishPolicy(principal.id, LOCAL, task_placement=True)
    version = f"{BASE}+{LOCAL}.g1.a1.cpu-cpu-cpu"
    prepare = NativeRecordingPreparation(
        Provider(), AdapterConfig(adapter_version=version), lambda *_: timedelta(seconds=3)
    )

    class AmbientProvider(Provider):
        def asr(self, audio, capture):
            return ASRResult("complete")

    ambient = replace(prepare, provider=AmbientProvider())
    anchors: dict[str, NewSequentialRecord] = {}

    def publish(job, result):
        ops, ctx = decode_request(result["native_batch"])
        policy.authorize_batch(principal, ops, ctx, job.id)
        assert len(ops) == 1 and isinstance(ops[0], AppendRaw)
        marker = ops[0].record
        assert isinstance(marker, NewSequentialRecord)
        expected = f"materials/{rid}/content" + (".m4a" if media == "audio/mp4" else ".wav")
        assert marker.payload["file_ref"]["path"] == expected
        anchors[marker.id] = marker

    def stage(job, result, phase):
        ops, ctx = decode_request(result["native_batch"])
        assert isinstance(ops[0], AppendRaw) and len(ops) > 1
        marker = ops[0].record
        request_id = stage_request_id(marker.event_start, marker.id, phase)
        policy.authorize_batch(principal, ops[1:], ctx, request_id, read_anchor=anchors.get)

    with (
        reference_reader(lambda *args: inbox.copy_reference("speech", *args)),
        intake.worker() as worker,
    ):
        worker.enable_split_processors(recover=True)
        assert worker.run_one(
            lambda job, stream: prepare(job, stream, phase="anchor") | {SPLIT_SETTINGS_KEY: {}},
            publish,
        )
        for _ in range(2):
            assert worker.run_processor(
                lambda job, stream, phase, frozen: (ambient if phase == "ambient" else prepare)(
                    job, stream, phase=phase
                ),
                stage,
            )
    status = intake.material_status(source, rid)
    assert status and status["state"] == "succeeded"
    processors = status["processors"]
    assert isinstance(processors, list)
    assert [p["state"] for p in processors] == ["succeeded", "succeeded"]


def test_material_path_requires_exact_scope_and_identity(principal):
    version = f"{BASE}+{LOCAL}.g1.a2.npu-cpu-cpu"
    policy = RecordingPublishPolicy(principal.id, LOCAL, task_placement=True)

    def build(path=MATERIAL, source=PHONE, v=version):
        return packet(version=v, channel=source, path=path, media_type="audio/mp4")

    capture, ops, ctx = build()
    policy.authorize_batch(principal, ops[:1], ctx, capture)
    combined_id, combined, _ = build(v=version.replace("npu", "cpu"))
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(principal, combined, ctx, combined_id)
    for source in ("web:upload", "phone:short", "desktop:" + "1" * 32, "phone:desktop_" + "1" * 32):
        rid, bad, _ = build(source=source)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, bad[:1], ctx, rid)
    for path in (
        MATERIAL.upper(),
        MATERIAL.replace("4cde", "1cde"),
        MATERIAL.replace("8012", "7012"),
        MATERIAL.replace("content", "other"),
        MATERIAL.replace(MATERIAL_ID, "invalid"),
    ):
        rid, bad, _ = build(path=path)
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(principal, bad[:1], ctx, rid)
    for profile, split in [(LOCAL, False), (PROFILE, True)]:
        suffix = ".g1.a2.cpu-cpu-cpu" if split else ""
        rid, bad, _ = build(v=f"{BASE}+{profile}{suffix}")
        with pytest.raises(PermissionDenied):
            RecordingPublishPolicy(principal.id, profile, split).authorize_batch(
                principal, bad[:1], ctx, rid
            )
    ref = ops[0].record.payload["file_ref"]
    for change in (
        {"path": "../" + MATERIAL},
        {"path": MATERIAL + ".bak"},
        {"path": MATERIAL[:-3] + "wav"},
        {"path": MATERIAL.replace("4cde", "4abc")},
        {"size": 12},
        {"sha256": "b" * 64},
    ):
        with pytest.raises(PermissionDenied):
            policy.authorize_batch(
                principal, [payload(ops[0], file_ref=ref | change)], ctx, capture
            )


def test_scope_rejects_every_foreign_operation_source_and_relationship(principal):
    capture, ops, ctx = packet()
    other, other_ops, _ = packet()
    audio, speaker, voice, transcript, ambient = ops
    assert [op.record.data_type for op in ops] == [
        "audio_ref",
        "local_speaker",
        "voiceprint",
        "transcript_segment",
        "ambient_sound",
    ]
    policy = RecordingPublishPolicy(principal.id, PROFILE)
    outside = dict(event_end=audio.record.event_end + timedelta(seconds=1))
    duplicate_key = raw_change(
        ambient,
        event_start=ambient.record.event_start + timedelta(milliseconds=5),
        id=deterministic_id(
            ambient.record.event_start + timedelta(milliseconds=5),
            "ambient_sound",
            VERSION,
            ambient.record.dedup_key,
        ),
    )
    cases = {
        "empty": (),
        "no-audio": ops[1:],
        "two-audio": (*ops, other_ops[0]),
        "duplicate-id": (*ops, ambient),
        "duplicate-key": (*ops, duplicate_key),
        "gps": (*ops, raw_change(ambient, data_type="gps_point", id=new_id())),
        "phone": (*ops, raw_change(ambient, data_type="phone_info", id=new_id())),
        "mark-processed": (*ops, MarkProcessed("adapter.recording", new_id())),
        "assert-type": (*ops, AssertTypeRevision("audio_ref", 0)),
        "forged-origin": (raw_change(audio, collection_channel_id="other"), *ops[1:]),
        "foreign-channel": (*ops[:-1], raw_change(ambient, collection_channel_id="other")),
        "relabel-whole-packet": tuple(raw_change(op, collection_channel_id="other") for op in ops),
        "placeholder": tuple(
            raw_change(op, collection_channel_id="recording_intake") for op in ops
        ),
        "foreign-source-system": (*ops[:-1], payload(ambient, source_system="ear")),
        "foreign-preprocessor": (*ops[:-1], raw_change(ambient, preprocessor_id="other")),
        "wrong-profile": (*ops[:-1], raw_change(ambient, preprocessor_version="different")),
        "empty-display": (*ops[:-1], raw_change(ambient, display_text=" ")),
        "non-sequential-envelope": (AppendRaw(make_raw("audio_ref", {}, start=START)),),
        "outside-time": (*ops[:-1], raw_change(ambient, **outside)),
        "foreign-audio": (*ops[:-1], payload(ambient, audio_ref_id=other_ops[0].record.id)),
        "detached-transcript": (audio, transcript),
        "orphan-speaker": (audio, speaker),
        "missing-voice": (audio, speaker, transcript),
        "unrelated-voice": (audio, speaker, voice, payload(transcript, voiceprint_id=None)),
        "foreign-transcript": (
            audio,
            speaker,
            payload(voice, transcript_segment_ids=[other_ops[3].record.id]),
            transcript,
        ),
        "malformed-vector": (audio, speaker, payload(voice, embedding={}), transcript),
        "malformed-transcript": (audio, speaker, voice, payload(transcript, overlap=1)),
        "foreign-key": (*ops[:-1], raw_change(ambient, dedup_key="different")),
        "foreign-id": (*ops[:-1], raw_change(ambient, id=new_id())),
        "foreign-path": (
            payload(audio, file_ref={**audio.record.payload["file_ref"], "path": "../secret.wav"}),
        ),
        "injected-payload-key": (*ops[:-1], payload(ambient, gps={"latitude": 1})),
        "forged-upstream": (
            payload(audio, upstream={**audio.record.payload["upstream"], "group_id": other}),
        ),
    }
    for case, batch in cases.items():
        try:
            policy.authorize_batch(principal, batch, ctx, capture)
        except PermissionDenied as exc:
            assert str(exc) == "access denied"
        else:
            pytest.fail(f"out-of-scope batch accepted: {case}")
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(principal, ops, ctx, other)
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(principal, ops, Context.feedback(other), capture)


@pytest.fixture
def deployment(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn, core_mvp_registry())
    operator = AuthOperator(pg_dsn)
    publisher = operator.issue_principal("adapter")
    legacy = operator.issue_principal("adapter", read_types={"gps_point"})
    return operator, publisher, legacy, RecordingPublishPolicy(publisher.principal_id, PROFILE)


def envelope(capture, ops, ctx):
    return {**json.loads(encode_request(ops, ctx)), "request_id": capture}


def headers(issued):
    return {"Authorization": "Bearer " + issued.token, "Content-Type": "application/json"}


RECEIPT = "/v1/recording-publish/receipt"


def test_receipt_sdk_never_sends_the_batch_or_accepts_an_unrelated_proof():
    capture, ops, ctx = packet()
    digest = fingerprint(ops, ctx)
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"codec": 1, "proof": "a" * 64})

    with RemoteStorageClient(
        "t" * 43, "http://localhost", transport=httpx.MockTransport(respond)
    ) as remote:
        assert not remote.verify_recording_receipt(capture, digest, ops[::-1])
        assert not remote.verify_recording_receipt(capture, digest, ops)
    assert calls == [("POST", RECEIPT, {"request_id": capture, "fingerprint": digest})]


@pytest.mark.postgres
@pytest.mark.parametrize("device", [False, True])
def test_pg_recording_stages_publish_separately_and_require_own_receipt(pg_dsn, deployment, device):
    operator, publisher, _, _ = deployment
    profile = LOCAL if device else PROFILE
    capture, ops, ctx = packet(
        version=f"{BASE}+{profile}.g1.a1.cpu-cpu-cpu",
        channel=PHONE if device else "demo:A",
        media_type="audio/mp4" if device else "audio/wav",
        path=MATERIAL if device else None,
    )
    marker, *derived = ops
    audio = marker.record
    policy = RecordingPublishPolicy(publisher.principal_id, profile, task_placement=True)
    service = StorageService(pg_dsn, recording_publish_policy=policy)
    client = service.client(publisher.token)
    reader = service.client(
        operator.issue_principal("api", read_types={"ambient_sound", "transcript_segment"}).token
    )
    speech = derived[:-1]
    ambient = derived[-1:]
    speech_id = stage_request_id(audio.event_start, audio.id, "speech")
    ambient_id = stage_request_id(audio.event_start, audio.id, "ambient")
    with pytest.raises(PermissionDenied):
        client.write(speech, ctx, request_id=speech_id)
    client.write([marker], ctx, request_id=capture).check()
    client.write(speech, ctx, request_id=speech_id).check()
    assert len(reader.query(Query("transcript_segment")).items) == 1
    assert not reader.query(Query("ambient_sound")).items

    # Scope the proof to a different write-only credential over the same DB.
    new_publisher = operator.issue_principal("adapter")
    another_service = StorageService(
        pg_dsn,
        recording_publish_policy=RecordingPublishPolicy(
            new_publisher.principal_id, profile, task_placement=True
        ),
    )
    with pytest.raises(PermissionDenied):
        another_service.client(new_publisher.token).write(ambient, ctx, request_id=ambient_id)
    first = client.write(ambient, ctx, request_id=ambient_id).check()
    replay = client.write(ambient, ctx, request_id=ambient_id).check()
    assert first == replay
    assert len(reader.query(Query("ambient_sound")).items) == 1
    assert client.recording_receipt(ambient_id, fingerprint(ambient, ctx))


@pytest.mark.postgres
def test_pg_recording_receipt_verifies_only_exact_publisher_and_ordered_writes(pg_dsn, deployment):
    operator, publisher, legacy, policy = deployment
    capture, ops, ctx = packet()
    digest = fingerprint(ops, ctx)
    body = {"request_id": capture, "fingerprint": digest}
    app = create_app_from_dsn(pg_dsn, recording_publish_policy=policy)
    with (
        TestClient(app) as http,
        RemoteStorageClient(
            publisher.token, "http://localhost", transport=TestTransport(http)
        ) as remote,
    ):
        assert not remote.verify_recording_receipt(capture, digest, ops)
        result = remote.write(ops, ctx, request_id=capture).check()
        assert remote.verify_recording_receipt(capture, digest, ops)
        assert not remote.verify_recording_receipt(new_id(), digest, ops)
        reply = http.post(RECEIPT, headers=headers(publisher), json=body)
        assert set(reply.json()) == {"codec", "proof"} and len(reply.content) < 100
        assert http.post(RECEIPT, headers=headers(legacy), json=body).status_code == 403
        assert http.post(RECEIPT, json=body).status_code == 401
        for bad in ({"fingerprint": "x"}, {"request_id": None}, {"scope": "foreign"}):
            assert (
                http.post(RECEIPT, headers=headers(publisher), json=body | bad).status_code == 422
            )
        changed = (*ops[:3], payload(ops[3], text="changed"), ops[4])
        assert not remote.verify_recording_receipt(capture, fingerprint(changed, ctx), changed)
        other = operator.issue_principal("adapter")
        other_app = create_app_from_dsn(
            pg_dsn, recording_publish_policy=RecordingPublishPolicy(other.principal_id, PROFILE)
        )
        with TestClient(other_app) as peer:
            assert peer.post(RECEIPT, headers=headers(other), json=body).json()["proof"] is None
        first, *rest = result.results
        for bad_results in (
            (),
            (first,),
            (replace(first, outcome="deduplicated"), *rest),
            (replace(first, index=1), *rest),
            (replace(first, id=new_id()), *rest),
            (replace(first, data_type="other"), *rest),
        ):
            with connection(pg_dsn) as conn:
                conn.execute(
                    "UPDATE storage.idempotency SET result_text=%s WHERE request_id=%s",
                    (encode_result(replace(result, results=bad_results)), capture),
                )
            assert not remote.verify_recording_receipt(capture, digest, ops)
        operator.set_grants(publisher.principal_id, read_types={"audio_ref"})
        with pytest.raises(PermissionDenied):
            remote.verify_recording_receipt(capture, digest, ops)
        with connection(pg_dsn) as conn:
            assert conn.execute("SELECT count(*) FROM storage.idempotency").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (len(ops),)


@pytest.mark.postgres
def test_pg_replay_is_atomic_and_rechecks_live_grants_rotation_and_revocation(pg_dsn, deployment):
    operator, publisher, legacy, policy = deployment
    capture, ops, ctx = packet()
    gps = AppendRaw(make_sequential("gps_point", {"latitude": 1, "longitude": 2}, start=START))
    store = PostgresStorage(pg_dsn).client("adapter")
    app = create_app_from_dsn(pg_dsn, recording_publish_policy=policy)
    with (
        TestClient(app) as http,
        RemoteStorageClient(
            publisher.token, "http://localhost", transport=TestTransport(http)
        ) as remote,
    ):
        remote.verify_recording_publish_identity()
        with pytest.raises(PermissionDenied):
            _ = remote.module  # Used by the model gateway to establish a generic claim.
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, (*ops, gps), ctx), headers=headers(publisher)
            ).status_code
            == 403
        )
        assert store.count(Query("audio_ref")) == store.count(Query("gps_point")) == 0
        with connection(pg_dsn) as conn:
            assert conn.execute("SELECT count(*) FROM storage.idempotency").fetchone() == (0,)
            assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (0,)
        first = remote.write(ops, ctx, request_id=capture)
        first.check()
        assert [r.outcome for r in first.results] == ["written"] * len(ops)
        assert remote.write(ops, ctx, request_id=capture) == first
        assert all(store.count(Query(op.record.data_type)) == 1 for op in ops)
        with connection(pg_dsn) as conn:
            assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (len(ops),)
        # Same receipt key does not bypass the scope check (403, not the normal
        # changed-fingerprint 422); a different but in-scope body does hit replay.
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, (*ops, gps), ctx), headers=headers(publisher)
            ).status_code
            == 403
        )
        changed = (*ops[:3], payload(ops[3], text="another synthetic sentence"), ops[4])
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, changed, ctx), headers=headers(publisher)
            ).status_code
            == 422
        )
        operator.set_grants(
            publisher.principal_id, read_types={"gps_point"}, subscribe_types={"gps_point"}
        )
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, ops, ctx), headers=headers(publisher)
            ).status_code
            == 403
        )
        operator.set_grants(publisher.principal_id)
        rotated = operator.rotate(publisher.principal_id)
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, ops, ctx), headers=headers(publisher)
            ).status_code
            == 401
        )
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, ops, ctx), headers=headers(rotated)
            ).status_code
            == 200
        )
        operator.revoke(rotated.principal_id)
        assert (
            http.post(
                "/v1/batches", json=envelope(capture, ops, ctx), headers=headers(rotated)
            ).status_code
            == 401
        )
        original = http.post(
            "/v1/batches", json=envelope(new_id(), (gps,), ctx), headers=headers(legacy)
        )
        assert original.status_code == 200 and store.count(Query("gps_point")) == 1


@pytest.mark.postgres
def test_pg_foreign_dedup_alias_cannot_leave_a_partial_batch(pg_dsn, deployment):
    _operator, publisher, legacy, policy = deployment
    capture, ops, ctx = packet()
    # Seed one conflicting key through the unscoped legacy owner; no checked
    # publication may re-use that row, even if the row would deduplicate silently.
    store = PostgresStorage(pg_dsn).client("adapter")
    service = StorageService(pg_dsn, recording_publish_policy=policy)
    alias = raw_change(ops[-1], id=new_id())
    service.client(legacy.token).write((alias,), ctx).check()
    with pytest.raises(PermissionDenied):
        service.client(publisher.token).write(ops, ctx, request_id=capture)
    assert store.count(Query("audio_ref")) == store.count(Query("transcript_segment")) == 0
    assert store.count(Query("ambient_sound")) == 1
    with connection(pg_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (1,)
        assert conn.execute("SELECT count(*) FROM storage.idempotency").fetchone() == (1,)


@pytest.mark.postgres
def test_pg_all_other_capability_routes_deny_publisher(pg_dsn, deployment):
    operator, publisher, legacy, policy = deployment
    # No broker connections are needed: the separate consumer gate must deny first.
    relay = RelayConfig(("nats://127.0.0.1:1",))
    app = create_app_from_dsn(pg_dsn, recording_publish_policy=policy, relay_config=relay)
    headers_ = headers(publisher)
    id_ = new_id()
    consumer = {"codec": 1, "consumer": "adapter.recording"}
    routes: list[tuple[str, str, Any]] = [
        ("GET", "/v1/identity", None),
        ("GET", "/v1/registry", None),
        ("POST", "/v1/read", {"codec": 1, "method": "get", "args": {"id": id_}}),
        (
            "POST",
            "/v1/read",
            {
                "codec": 1,
                "method": "is_processed",
                "args": {"consumer": "adapter.recording", "event_id": id_},
            },
        ),
        ("POST", "/v1/snapshots", {"codec": 1}),
        ("DELETE", f"/v1/snapshots/{id_}", None),
        ("POST", "/v1/location-intake", {}),
        ("GET", "/v1/location-intake", None),
        ("GET", f"/v1/location-intake/{id_}", None),
        ("POST", "/v1/source-evidence", {}),
        (
            "POST",
            "/v1/coverage/week",
            {"days": [{"start": START, "end": "2026-01-02T00:00:00Z"}], "include_chat": False},
        ),
        ("GET", "/v1/scheduler/state", None),
        ("POST", "/v1/llm/call-id-check", {"call_id": id_}),
        (
            "POST",
            "/v1/llm/preflight",
            {
                "caller_module": "adapter",
                "request_event_id": id_,
                "root_feedback_id": "system",
                "depth": 0,
                "started_at": START,
            },
        ),
        ("GET", "/v1/management/plugins", None),
        (
            "POST",
            "/v1/management/requests",
            {"request_id": id_, "module": "adapter", "action": "status"},
        ),
        ("POST", f"/v1/management/credentials/{id_}/claim", {}),
        ("GET", f"/v1/history/jobs/{id_}", None),
        ("POST", f"/v1/history/jobs/{id_}/claim", {}),
        (
            "POST",
            f"/v1/history/jobs/{id_}/commit",
            {
                "claim_token": "a" * 43,
                "fence": 1,
                "request_id": id_,
                "outcome": "completed",
                "batch": json.loads(encode_request([], Context.system())),
            },
        ),
        ("POST", f"/v1/history/jobs/{id_}/requests", {"item_id": id_, "request_event_id": id_}),
        ("POST", f"/v1/history/jobs/{id_}/assignments/claim", {"consumer": consumer["consumer"]}),
        ("POST", "/v1/history/reevaluations/list", {}),
        *(
            ("POST", f"/v1/consumers/{method}", consumer)
            for method in ("register", "fetch", "deadletters")
        ),
        *(
            ("POST", f"/v1/consumers/{method}", {**consumer, "delivery_token": "a" * 43})
            for method in ("ack", "nack")
        ),
        ("POST", "/v1/consumers/replay", {**consumer, "delivery_id": id_}),
    ]
    with TestClient(app) as http:
        dedicated = "/v1/recording-publish/identity"
        assert http.get(dedicated, headers=headers_).json() == {
            "codec": 1,
            "scope": "recording_publish",
        }
        assert http.get(dedicated, headers=headers(legacy)).status_code == 403
        assert http.get("/v1/identity", headers=headers(legacy)).json() == {
            "codec": 1,
            "module": "adapter",
        }
        for method, path, body in routes:
            response = http.request(method, path, headers=headers_, json=body)
            assert response.status_code == 403, (method, path, response.text)
        operator.set_grants(
            publisher.principal_id, read_types={"audio_ref"}, subscribe_types={"audio_ref"}
        )
        assert (
            http.post("/v1/consumers/register", headers=headers_, json=consumer).status_code == 403
        )
    consumers = StorageService(
        pg_dsn, recording_publish_policy=policy, relay_config=relay
    ).consumers
    assert consumers is not None
    with pytest.raises(PermissionDenied):
        consumers.register(publisher.token, RegisterConsumer(consumer="adapter.recording"))
    with connection(pg_dsn) as conn:
        for table in ("consumers", "snapshot_leases", "idempotency", "outbox"):
            assert conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("storage", table))
            ).fetchone() == (0,)


def test_npu_placement_requires_release_profile_and_exact_bf16_transcript(principal):
    from ear_recording_contracts.native_audio import NPU_MODEL_VERSION

    profile = "local-" + "3" * 64
    version = f"{BASE}+{profile}.g2.a3.npu-cpu-cpu"
    policy = RecordingPublishPolicy(principal.id, profile, task_placement=True)
    capture, ops, ctx = packet(version=version)
    marker, speaker, voice, transcript, ambient = ops
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(principal, ops, ctx, capture)
    valid = payload(transcript, model_version=NPU_MODEL_VERSION)
    policy.authorize_batch(principal, [marker, speaker, voice, valid, ambient], ctx, capture)
    policy.authorize_batch(principal, [marker], ctx, capture)
    audio = marker.record
    assert isinstance(audio, NewSequentialRecord)
    phases: tuple[RecordingPhase, ...] = ("speech", "ambient")
    for phase, records in zip(phases, ([speaker, voice, valid], [ambient]), strict=True):
        key = stage_request_id(audio.event_start, audio.id, phase)
        policy.authorize_batch(principal, records, ctx, key, read_anchor=lambda _: audio)
    for bad in ["synthetic-1", "local-" + "f" * 63, "local-" + "X" * 64]:
        rejected = RecordingPublishPolicy(principal.id, bad, task_placement=True)
        cid, packet_ops, context = packet(version=f"{BASE}+{bad}.g2.a3.npu-cpu-cpu", silence=True)
        with pytest.raises(PermissionDenied):
            rejected.authorize_batch(principal, packet_ops, context, cid)
    cid, cpu, context = packet(version=version.replace("npu", "cpu"))
    with pytest.raises(PermissionDenied):
        policy.authorize_batch(
            principal,
            [*cpu[:3], payload(cpu[3], model_version=NPU_MODEL_VERSION), cpu[4]],
            context,
            cid,
        )
