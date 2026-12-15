import json
import sys

import pytest
from ear_adapter.task_placement import PlacementUnavailable, bind_placement


@pytest.mark.parametrize("moss", ["cpu", "cuda"])
def test_task_frame_is_frozen_and_only_carries_declared_placement(moss):
    native = {"launcher_argv": ["/opt/ear-c32/offline/recognize"], "adapter_version": "ear+v1"}
    original = json.dumps(native).encode()
    fields = {"moss_device": moss, "ecapa_device": "cpu", "panns_device": "cpu"}
    bound = bind_placement(original, fields, (3, 7))
    fields["moss_device"] = "cuda" if moss == "cpu" else "cpu"
    fresh = bind_placement(original, fields, (4, 7))
    assert json.loads(bound) == {
        "launcher_argv": [*native["launcher_argv"], "--ear-placement", f"{moss}-cpu-cpu"],
        "adapter_version": f"ear+v1.g3.a7.{moss}-cpu-cpu",
    }
    assert fresh != bound and json.loads(original) == native


@pytest.mark.parametrize(
    "patch",
    [
        {"resident": 1},
        {"resident": "true"},
        {"split_threshold": True},
        {"split_threshold": "1"},
        {"split_threshold": 0.9},
        {"split_threshold": 30.1},
        {"split_threshold": float("nan")},
        {"split_threshold": float("inf")},
        {"dynamic_tokens": 1},
        {"dynamic_tokens": "false"},
        {"tokens_per_second": 7},
        {"tokens_per_second": 129},
        {"tokens_per_second": 32.0},
        {"tokens_per_second": True},
        {"max_new_tokens": 127},
        {"max_new_tokens": 2049},
        {"max_new_tokens": 128.0},
        {"max_new_tokens": "512"},
        {"unknown": False},
    ],
)
def test_invalid_processing_preferences_are_rejected_before_admission(patch):
    fields = {"moss_device": "cpu", "ecapa_device": "cpu", "panns_device": "cpu"}
    with pytest.raises(PlacementUnavailable):
        bind_placement(b"{}", fields | patch, (1, 1))


@pytest.mark.parametrize(
    ("patch", "expected", "generation"),
    [
        ({}, (True, 1.0), (True, 32, 2048)),
        ({"resident": False, "split_threshold": 1.5}, (False, 1.5), (True, 32, 2048)),
        ({"split_threshold": 30, "tokens_per_second": 128}, (True, 30.0), (True, 128, 2048)),
        (
            {"dynamic_tokens": False, "tokens_per_second": 8, "max_new_tokens": 128},
            (True, 1.0),
            (False, 8, 128),
        ),
    ],
)
def test_bundled_settings_do_not_reconfigure_external_services(
    tmp_path, patch, expected, generation
):
    from ear_adapter.module_runtime import _settings

    lane = tmp_path / "synthetic"
    lane.mkdir(mode=0o700)
    for directory in ("scratch", "worker-policy", "spool"):
        (lane / directory).mkdir(mode=0o700)
    frame = {
        "version": 1,
        "subject": lane.name,
        "global_settings": {"moss_device": "cpu", "ecapa_device": "cpu", "panns_device": "cpu"}
        | patch,
        "global_revision": 4,
        "account_revision": 2,
        "settings": {
            "spool_root": str(lane / "spool"),
            "scratch_dir": str(lane / "scratch"),
            "module_state_dir": str(lane / "worker-policy"),
            "adapter_version": "ear-native/0.1.0+synthetic",
            "offline_isolated": True,
            "launcher_argv": [sys.executable, "--ear-task-settings"],
            "ffmpeg_path": sys.executable,
            "ffprobe_path": sys.executable,
            "storage_url": "http://127.0.0.1:1",
            "storage_token": "s" * 43,
        },
    }
    raw = json.dumps(frame).encode()
    _, local = _settings(raw, bundled=True)
    _, external = _settings(raw)
    assert (local.resident, local.split_threshold) == expected
    assert type(local.split_threshold) is float
    assert (external.resident, external.split_threshold) == (False, None)
    assert local.command == external.command == (sys.executable, "--ear-placement", "cpu-cpu-cpu")

    # Stop after constructing the actual provider, before opening Storage or claiming work.
    from unittest.mock import patch as spy

    from ear_adapter import native_worker_cli as cli

    policy = lane / "worker-policy/module-center-state.json"
    policy.touch(mode=0o600)
    policy.write_text(json.dumps({"version": 3, "recording_upload_enabled": True}))
    stop = cli._Shutdown(lambda: True)
    with spy.object(
        cli, "ChunkedRecognitionProvider", wraps=cli.ChunkedRecognitionProvider
    ) as init:
        assert cli._run(local, stop, watch=False, bundled=True) == "stopped"
        assert cli._run(external, stop, watch=False) == "stopped"
        assert [c.kwargs["generation"] for c in init.call_args_list] == [generation, None]
        assert [
            (c.kwargs["resident"], c.kwargs["split_threshold"]) for c in init.call_args_list
        ] == [
            expected,
            (False, None),
        ]


def test_unprovisioned_placement_cannot_be_reported_as_applied():
    frame = b'{"launcher_argv":["/opt/trusted-old"],"adapter_version":"ear+v1"}'
    for selection in (("cpu", "cpu", "cpu"), ("cuda", "cuda", "cpu"), ("path", "cpu", "cpu")):
        fields: dict[str, str] = dict(
            zip(("moss_device", "ecapa_device", "panns_device"), selection, strict=True)
        )
        with pytest.raises(PlacementUnavailable):
            bind_placement(frame, fields, (2, 3))


def test_npu_is_a_sealed_release_capability_not_an_external_preference(tmp_path, monkeypatch):
    from ear_adapter import bundled

    grant = {"sha256": "a" * 64, "cuda": False}
    for override in (
        {"npu": False},
        {"npu": 1},
        {"npu": True, "cuda": True},
        {"npu": True, "other": False},
    ):
        with pytest.raises(ValueError):
            bundled.Bundle(tmp_path, grant | override)
    bundle = bundled.Bundle(tmp_path, grant | {"npu": True})
    seen = []
    monkeypatch.setattr(bundled, "verify", lambda *_: None)
    monkeypatch.setattr(
        bundled, "check", lambda root, digest, device, scratch, phase: seen.append((device, phase))
    )
    fields = {"moss_device": "cuda", "ecapa_device": "cpu", "panns_device": "cpu"}
    for pref, device in (("cuda", "npu"), ("npu", "npu"), ("cpu", "cpu")):
        settings = fields | {"moss_device": pref}
        frozen = bundle.prepare(tmp_path, tmp_path, settings)
        assert seen[-2:] == [(device, "speech"), ("cpu", "ambient")]
        assert settings["moss_device"] == pref and frozen["moss_device"] == device
    fields["moss_device"] = "npu"
    for cuda in (False, True):
        with pytest.raises(ValueError):
            bundled.Bundle(tmp_path, grant | {"cuda": cuda}).prepare(tmp_path, tmp_path, fields)
    raw = json.dumps(dict(bundle)).encode()
    with pytest.raises(PlacementUnavailable):
        bind_placement(raw, fields, (1, 2))
    for revisions in [(0, 1), (1, 2**31)]:
        with pytest.raises(PlacementUnavailable):
            bind_placement(raw, fields, revisions, npu=True)
    for key in ("ecapa_device", "panns_device"):
        with pytest.raises(PlacementUnavailable):
            bind_placement(raw, fields | {key: "npu"}, (1, 2), npu=True)
    assert (
        json.loads(bind_placement(raw, fields, (1, 2), npu=True))["launcher_argv"][-1]
        == "npu-cpu-cpu"
    )

    def unavailable(root, digest, placement, scratch, phase):
        if phase == "speech":
            assert placement == "npu"
            raise RuntimeError
        assert placement == "cpu"

    monkeypatch.setattr(bundled, "check", unavailable)
    prepared = bundle.prepare(tmp_path, tmp_path, fields)
    assert prepared["moss_device"] == "npu" and prepared["speech_auto_process"] is False
    with pytest.raises(RuntimeError):
        bundle.prepare(tmp_path, tmp_path, fields | {"ambient_enabled": False})


@pytest.mark.skipif(sys.platform != "linux", reason="Linux recognition process")
def test_npu_bundled_preparation_selects_parallel_pools_by_effective_stage(tmp_path):
    from dataclasses import replace

    from ear_adapter import native_worker_cli as cli

    base = cli.Settings(
        spool_root=tmp_path,
        scratch_dir=tmp_path,
        version="ear-native/0.1.0+local.g1.a1.npu-cpu-cpu",
        command=(sys.executable, "--ear-placement", "npu-cpu-cpu"),
        ffmpeg=sys.executable,
        ffprobe=sys.executable,
        storage_url="http://127.0.0.1:1",
        storage_token="s" * 43,
        resident=True,
        split_threshold=1.0,
        generation=(True, 32, 2048),
        npu=True,
    )
    speech_npu = cli._preparation(base, bundled=True, stage="speech").provider
    assert isinstance(speech_npu, cli.ChunkedRecognitionProvider)
    assert speech_npu._resident is True and speech_npu._parallel_windows == 6

    speech_npu_oneshot = cli._preparation(
        replace(base, resident=False), bundled=True, stage="speech"
    ).provider
    assert isinstance(speech_npu_oneshot, cli.ChunkedRecognitionProvider)
    assert speech_npu_oneshot._resident is False and speech_npu_oneshot._parallel_windows == 6

    ambient_npu = cli._preparation(base, bundled=True, stage="ambient").provider
    assert isinstance(ambient_npu, cli.ChunkedRecognitionProvider)
    assert ambient_npu._resident is False and ambient_npu._parallel_windows == 4

    cpu_fallback = replace(
        base,
        version="ear-native/0.1.0+local.g1.a1.cpu-cpu-cpu",
        command=(sys.executable, "--ear-placement", "cpu-cpu-cpu"),
    )
    speech_cpu = cli._preparation(cpu_fallback, bundled=True, stage="speech").provider
    assert isinstance(speech_cpu, cli.ChunkedRecognitionProvider)
    assert speech_cpu._resident is True and speech_cpu._parallel_windows == 1
