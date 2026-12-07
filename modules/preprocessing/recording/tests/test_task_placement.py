import json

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


def test_unprovisioned_placement_cannot_be_reported_as_applied():
    frame = b'{"launcher_argv":["/opt/trusted-old"],"adapter_version":"ear+v1"}'
    for selection in (("cpu", "cpu", "cpu"), ("cuda", "cuda", "cpu"), ("path", "cpu", "cpu")):
        fields: dict[str, str] = dict(
            zip(("moss_device", "ecapa_device", "panns_device"), selection, strict=True)
        )
        with pytest.raises(PlacementUnavailable):
            bind_placement(frame, fields, (2, 3))
