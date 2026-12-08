"""A real archive transform, synthetic daemon transport. No Docker mutations."""

import copy
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

HERE = Path(__file__).parent.resolve()
sys.path.insert(0, str(HERE))
try:
    import ui_release_image as ui
finally:
    sys.path.pop(0)


JS = b"'use strict'; // new verified UI\n"
PIN = hashlib.sha256(JS).hexdigest()
PREFIX = ["/usr/bin/docker", "--config", "/proc/self/fd", "--host", "unix:///example/docker.sock"]


def _bytes(tar, name):
    stream = tar.extractfile(name)
    assert stream is not None
    with stream:
        return stream.read()


def _fixture(kind="manifest", bad=False, bad_binding=False):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as t:
        ui._put(t, "unrelated", b"synthetic inherited bytes")
    old_layer = raw.getvalue()
    diff = ui._digest(old_layer)
    cfg = {
        "architecture": "amd64",
        "os": "linux",
        "config": {"User": "10001", "Entrypoint": ["/app/api"], "Labels": {"example": "kept"}},
        "history": [{"created_by": "base"}],
        "rootfs": {"type": "layers", "diff_ids": [diff]},
        "created": "1970-01-01T00:00:00Z",
        "arbitrary_extension": {"retain": [0, True, "x"]},
    }
    data = ui._json(cfg)
    cfg_id = ui._digest(data)
    encoded = gzip.compress(old_layer, mtime=0) if kind != "classic" else old_layer
    if bad:
        encoded = gzip.compress(b"wrong layer", mtime=0)
    layer_id = ui._digest(encoded)
    manifest = ui._json(
        {
            "schemaVersion": 2,
            "config": {"digest": cfg_id if not bad_binding else ui._digest(b"wrong")},
            "layers": [{"digest": layer_id}],
        }
    )
    mid = ui._digest(manifest)
    index = ui._json({"schemaVersion": 2, "manifests": [{"digest": mid}]})
    iid = ui._digest(index)
    name, member = (
        (ui._blob(cfg_id), ui._blob(layer_id))
        if kind != "classic"
        else (cfg_id[7:] + ".json", "old/layer.tar")
    )
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as t:
        ui._put(t, name, data)
        ui._put(t, member, encoded)
        ui._put(t, ui._blob(mid), manifest)
        ui._put(t, ui._blob(iid), index)
        ui._put(t, "index.json", b"{}")
        ui._put(
            t,
            "manifest.json",
            ui._json(
                [
                    {
                        "Config": name,
                        "RepoTags": ["must-not:overwrite"],
                        "Layers": [member],
                    }
                ]
            ),
        )
    old = {
        "Id": {"classic": cfg_id, "manifest": mid, "index": iid}[kind],
        "Config": cfg["config"],
        "RootFS": {"Type": "layers", "Layers": [diff]},
        "Size": 123456,
    }
    archive.seek(0)
    return old, archive, cfg, encoded


@pytest.mark.parametrize("kind", ["classic", "manifest", "index"])
def test_digest_bound_derivation_is_deterministic_untagged_and_one_regular_file(kind):
    old, archive, cfg, encoded = _fixture(kind)
    original = copy.deepcopy(old)
    candidate = io.BytesIO()
    mid, cid, ids = ui._derive(archive, candidate, old, JS)
    assert old == original
    archive.seek(0)
    second = io.BytesIO()
    assert ui._derive(archive, second, old, JS) == (mid, cid, ids)
    assert second.getvalue() == candidate.getvalue()
    with tarfile.open(fileobj=candidate) as t:

        def get(name):
            return _bytes(t, name)

        m = json.loads(get("manifest.json"))[0]
        assert m["RepoTags"] is None
        index = json.loads(get("index.json"))
        assert index["manifests"] == [ui._desc(mid, len(get(ui._blob(mid))), "manifest.v1+json")]
        assert len(m["Layers"]) == 2 and get(m["Layers"][0]) == encoded
        payload = get(m["Layers"][1])
        assert m["Layers"][1] == ui._blob(ids[-1]) and ui._digest(payload) == ids[-1]
        assert m["Config"] == ui._blob(cid) and ui._digest(get(m["Config"])) == cid
        derived = json.loads(get(m["Config"]))
        assert derived["history"].pop() == {"created_by": "ear: verified UI file replacement"}
        assert derived["rootfs"]["diff_ids"].pop() == ids[-1]
        assert derived == cfg
        with tarfile.open(fileobj=io.BytesIO(payload)) as inner:
            (only,) = inner.getmembers()
            assert only.name == ui.TARGET and only.type == tarfile.REGTYPE
            assert (only.uid, only.gid, only.mode, only.mtime) == (0, 0, 0o644, 0)
            assert _bytes(inner, only) == JS


@pytest.mark.parametrize("bad,bad_binding", [(True, False), (False, True)])
def test_rejects_wrong_source_layers_and_unrelated_manifest_config(bad, bad_binding):
    old, archive, _, _ = _fixture(bad=bad, bad_binding=bad_binding)
    with pytest.raises(ui.ImageError):
        ui._derive(archive, io.BytesIO(), old, JS)


@pytest.mark.parametrize("corruption", [None, "missing-manifest", "rootfs", "config"])
def test_build_readback_checks_no_tags_or_run(tmp_path, monkeypatch, corruption):
    old, archive, _, _ = _fixture()
    js = tmp_path / "reviewed.js"
    js.write_bytes(JS)
    commands = []
    loaded = {}

    def save(prefix, image, dest, limit):
        assert prefix == PREFIX and limit > len(archive.getvalue()) and image == old["Id"]
        commands.append("save")
        dest.write(archive.getvalue())
        dest.seek(0)

    def load(prefix, stream):
        assert prefix == PREFIX
        commands.append("load")
        with tarfile.open(fileobj=stream) as t:
            idx = json.loads(_bytes(t, "index.json"))["manifests"][0]["digest"]
            m = json.loads(_bytes(t, "manifest.json"))[0]
            c = json.loads(_bytes(t, m["Config"]))
            loaded.update(
                manifest=idx,
                config="sha256:" + m["Config"].split("/")[-1],
                rootfs={"Type": "layers", "Layers": c["rootfs"]["diff_ids"]},
            )

    def inspect(prefix, image):
        assert prefix == PREFIX
        commands.append("inspect")
        if image == old["Id"]:
            return old
        if corruption == "missing-manifest" and image == loaded["manifest"]:
            raise subprocess.CalledProcessError(1, "inspect")
        assert image in (loaded["config"], loaded["manifest"])
        return {
            "Id": image,
            "RootFS": old["RootFS"] if corruption == "rootfs" else loaded["rootfs"],
            "Config": {} if corruption == "config" else old["Config"],
        }

    # The archive and daemon are synthetic; host disk pressure is tested separately below.
    monkeypatch.setattr(ui.shutil, "disk_usage", lambda *_: type("Usage", (), {"free": 1 << 35})())
    monkeypatch.setattr(ui, "_inspect", inspect)
    monkeypatch.setattr(ui, "_save", save)
    monkeypatch.setattr(ui, "_load", load)
    if corruption in ("rootfs", "config"):
        with pytest.raises(ui.ImageError):
            ui.build_image(PREFIX, old["Id"], js, PIN, scratch=tmp_path)
    else:
        actual = ui.build_image(PREFIX, old["Id"], js, PIN, scratch=tmp_path)
        assert actual == loaded["config" if corruption == "missing-manifest" else "manifest"]
    assert commands[:4] == ["inspect", "save", "load", "inspect"]
    assert list(tmp_path.iterdir()) == [js]


def test_invalid_inputs_fail_before_docker(tmp_path, monkeypatch):
    js = tmp_path / "js"
    js.write_bytes(JS)
    link = tmp_path / "link"
    link.symlink_to(js)
    base = ui._digest(b"base")
    monkeypatch.setattr(ui, "_inspect", lambda *_: pytest.fail("unexpected Docker access"))
    for prefix, img, path, pin in (
        (PREFIX, "latest", js, PIN),
        (PREFIX, base, js, "a" * 64),
        (PREFIX, base, link, PIN),
        (["/usr/bin/docker", "--host", "tcp://example"], base, js, PIN),
        (["docker", "--host", "unix:///tmp/s"], base, js, PIN),
    ):
        with pytest.raises((OSError, ui.ImageError)):
            ui.build_image(prefix, img, path, pin, scratch=tmp_path)
    os.chmod(tmp_path, 0o755)
    with pytest.raises(ui.ImageError):
        ui.build_image(PREFIX, base, js, PIN, scratch=tmp_path)


def test_small_scratch_rejected_before_save(tmp_path, monkeypatch):
    old, *_ = _fixture()
    js = tmp_path / "js"
    js.write_bytes(JS)
    monkeypatch.setattr(ui, "_inspect", lambda *_: old)
    monkeypatch.setattr(ui, "_save", lambda *_: pytest.fail("must not save"))
    monkeypatch.setattr(ui.shutil, "disk_usage", lambda *_: type("Usage", (), {"free": 32})())
    with pytest.raises(ui.ImageError, match="space"):
        ui.build_image(PREFIX, old["Id"], js, PIN, scratch=tmp_path)


def test_bounded_stream_keeps_oversize_chunk_out_of_destination():
    out = io.BytesIO()
    with pytest.raises(ui.ImageError, match="budget"):
        ui._capture([sys.executable, "-c", "print('x'*1000)"], out, 16, 10)
    assert len(out.getvalue()) <= 16


def test_expanded_layer_limit_and_duplicate_manifest_refused(monkeypatch):
    old, archive, *_ = _fixture()
    monkeypatch.setattr(ui, "MAX_EXPANDED", 100)
    with pytest.raises(ui.ImageError, match="budget"):
        ui._derive(archive, io.BytesIO(), old, JS)
    archive.seek(0)
    with tarfile.open(fileobj=archive, mode="a") as t:
        ui._put(t, "manifest.json", b"[]")
    archive.seek(0)
    with pytest.raises(ui.ImageError, match="ambiguous"):
        ui._derive(archive, io.BytesIO(), old, JS)
