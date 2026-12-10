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
