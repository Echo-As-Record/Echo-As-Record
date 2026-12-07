import json
import sqlite3
from io import BytesIO

import pytest
from ear_contracts.source_material import Material
from ear_materials import (
    Inbox,
    InvalidPayload,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
    Route,
)

SOURCE = "phone:synthetic"


def policy(target="recording", *, max_bytes=32):
    return Policy(
        [Route(source=SOURCE, kind="audio", versions=(1,), target=target, max_bytes=max_bytes)]
    )


def material(**fields):
    return Material.model_validate(
        {
            "kind": "audio",
            "version": 1,
            "material_id": "clip-1",
            "captured_at": "2026-01-02T03:04:05Z",
            "media_type": "audio/wav",
        }
        | fields
    )


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "private"
    path.mkdir(mode=0o700)
    return path


def test_policy_rejects_routing_and_identity_errors(root):
    inbox = Inbox(root)

    # No payload is read for an unconfigured source or an unsupported version.
    class Unread(BytesIO):
        def read(self, *args):
            pytest.fail("body read")

    with pytest.raises(MaterialRejected):
        inbox.accept("phone:other", material(), Unread(), policy())
    with pytest.raises(MaterialRejected):
        inbox.accept(SOURCE, material(version=2), Unread(), policy())
    with pytest.raises(MaterialRejected):
        inbox.accept(SOURCE, material(), BytesIO(b"x" * 33), policy())
    assert (
        inbox.deliver_once("recording", lambda *_: pytest.fail("nothing was committed")) == "idle"
    )


def test_pins_destination_and_replays_after_restart_and_policy_removal(root):
    first = Inbox(root).accept(SOURCE, material(), BytesIO(b"orig"), policy())
    inbox = Inbox(root)
    repeat = inbox.accept(SOURCE, material(), BytesIO(b"orig"), Policy([]))
    assert repeat.id == first.id and repeat.duplicate and repeat.state == "accepted"
    with pytest.raises(MaterialConflict):
        inbox.accept(SOURCE, material(), BytesIO(b"different length"), policy("new"))
    with pytest.raises(MaterialConflict):
        inbox.accept(SOURCE, material(capture_id="changed"), BytesIO(b"orig"), policy())
    second = inbox.accept(SOURCE, material(material_id="clip-2"), BytesIO(b"next"), policy("new"))
    seen = []

    def receive(job, stream):
        seen.append((job.id, job.target, stream.read()))
        # Another pump cannot read the same job while this one is in flight.
        assert Inbox(root).deliver_once(job.target, receive) == "busy"

    assert inbox.deliver_once("new", receive) == "dispatched"
    assert inbox.deliver_once("recording", receive) == "dispatched"
    assert seen == [(second.id, "new", b"next"), (first.id, "recording", b"orig")]
    assert inbox.accept(SOURCE, material(), BytesIO(b"orig"), Policy([])).state == "dispatched"


def test_failure_leaves_job_and_corruption_does_not_run_handler(root):
    inbox = Inbox(root)
    first = inbox.accept(SOURCE, material(), BytesIO(b"orig"), policy())
    calls = []

    def fail(job, stream):
        calls.append((job.id, stream.read()))
        raise MaterialUnavailable("downstream offline or outcome unknown")

    with pytest.raises(MaterialUnavailable):
        inbox.deliver_once("recording", fail)
    with pytest.raises(MaterialUnavailable):
        Inbox(root).deliver_once("recording", fail)
    assert calls == [(first.id, b"orig")] * 2
    with sqlite3.connect(root / "materials.sqlite3") as db:
        db.execute("UPDATE materials_v1 SET payload=? WHERE id=?", (b"evil", first.id))
    with pytest.raises(MaterialUnavailable):
        inbox.deliver_once("recording", lambda *_: pytest.fail("corrupted payload delivered"))


def test_terminal_invalid_does_not_block_later_material(root):
    inbox = Inbox(root)
    inbox.accept(SOURCE, material(), BytesIO(b"bad"), policy())
    inbox.accept(SOURCE, material(material_id="second"), BytesIO(b"ok"), policy())

    def reject(_job, _stream):
        raise InvalidPayload

    assert inbox.deliver_once("recording", reject) == "rejected"
    assert inbox.accept(SOURCE, material(), BytesIO(b"bad"), policy()).state == "rejected"

    def read_next(_job, stream):
        assert stream.read() == b"ok"

    assert inbox.deliver_once("recording", read_next) == "dispatched"


def test_private_policy_and_declared_destination(root):
    conf = root / "policy.json"
    targets = [{"id": "recording", "accepts": {"audio": [1]}}]
    route = {
        "source": SOURCE,
        "kind": "audio",
        "versions": [1],
        "target": "recording",
        "max_bytes": 32,
    }
    conf.write_text(json.dumps({"targets": targets, "routes": [route]}))
    conf.chmod(0o644)  # Explicitly exercise rejection of a non-private policy file.
    with pytest.raises(MaterialUnavailable):
        Policy.from_file(conf)
    conf.chmod(0o600)
    assert Policy.from_file(conf).limit(SOURCE, "audio", 1) == 32
    conf.write_text(json.dumps({"targets": targets, "routes": [route | {"versions": [2]}]}))
    with pytest.raises(MaterialUnavailable):
        Policy.from_file(conf)
    conf.unlink()
    conf.symlink_to(root / "not-present")
    with pytest.raises(MaterialUnavailable):
        Policy.from_file(conf)


def test_phone_metadata_vectors_match_wire_schema():
    from pathlib import Path

    from jsonschema import Draft202012Validator, FormatChecker

    repo = Path(__file__).resolve().parents[4]
    schema = json.loads(
        (repo / "contracts/source-material/source-material-v1.schema.json").read_text()
    )
    vectors = repo / "modules/core/ingest/tests/vectors/source-materials.json"
    validate = Draft202012Validator(schema, format_checker=FormatChecker())
    for item in json.loads(vectors.read_text()).values():
        validate.validate(item)
        assert Material.model_validate(item).model_dump(exclude_none=True) == item
