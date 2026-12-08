"""Derive an untagged, offline, single-file UI image. The caller owns daemon binding/locks.

Never extract the saved rootfs, run a container, pull, or import a caller-supplied image.
The only Docker inputs are a pinned local endpoint and a full immutable image ID.
"""

import gzip
import hashlib
import io
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import IO, BinaryIO

TARGET = "app/.venv/lib/python3.12/site-packages/ear_api/static/results-settings.js"
MAX_JS = 1024 * 1024
MAX_META = 2 * 1024**2
MAX_ARCHIVE = 2 * 1024**3
MAX_EXPANDED = 4 * 1024**3
RESERVE = 128 * 1024**2
BLOCK = 1024**2
OCI = "application/vnd.oci.image."
ENV = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent"}


class ImageError(ValueError):
    pass


def _need(condition: object, reason: str) -> None:
    if not condition:
        raise ImageError(reason)


def _id(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", value))


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _blob(digest: str) -> str:
    _need(_id(digest), "invalid digest")
    return "blobs/sha256/" + digest[7:]


def _json(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def _file(tar: tarfile.TarFile, name: str, size: int, stream: IO[bytes]) -> None:
    item = tarfile.TarInfo(name)
    item.mode = 0o644
    item.size = size
    tar.addfile(item, stream)


def _put(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    _file(tar, name, len(data), io.BytesIO(data))


def _layer(js: bytes) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        _put(tar, TARGET, js)
    return out.getvalue()


def _desc(digest: str, size: int, kind: str) -> dict:
    return {"digest": digest, "size": size, "mediaType": OCI + kind}


def _read_js(path: Path, expected: str) -> bytes:
    _need(bool(re.fullmatch(r"[0-9a-f]{64}", expected)), "invalid JS digest")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        s = os.fstat(f.fileno())
        _need(stat.S_ISREG(s.st_mode) and 0 < s.st_size <= MAX_JS, "invalid JS file")
        data = f.read(MAX_JS + 1)
    _need(len(data) == s.st_size and _digest(data)[7:] == expected, "JS digest mismatch")
    return data


def _prefix(argv: Sequence[str]) -> list[str]:
    p = list(argv)
    _need(len(p) in (3, 5) and Path(p[0]).is_absolute(), "expected pinned local Docker CLI")
    _need(len(p) == 3 or p[1:3] == ["--config", "/proc/self/fd"], "unexpected Docker config")
    _need(p[-2] == "--host" and p[-1].startswith("unix:///"), "expected pinned Unix socket")
    return [p[0], "--config", "/proc/self/fd", *p[-2:]]


def _capture(argv: list[str], dst: BinaryIO, limit: int, seconds: int) -> None:
    deadline = time.monotonic() + seconds
    with subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=ENV,
    ) as p:
        assert p.stdout is not None
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(p.stdout, selectors.EVENT_READ)
                while True:
                    _need(time.monotonic() < deadline, "Docker read timed out")
                    _need(sel.select(max(0, deadline - time.monotonic())), "Docker read timed out")
                    data = os.read(p.stdout.fileno(), BLOCK)
                    if not data:
                        break
                    _need(dst.tell() + len(data) <= limit, "Docker output exceeds budget")
                    dst.write(data)
            code = p.wait(timeout=max(1, deadline - time.monotonic()))
            if code:
                raise subprocess.CalledProcessError(code, argv)
        finally:
            if p.poll() is None:
                p.kill()
    dst.seek(0)


def _inspect(prefix: list[str], digest: str) -> dict:
    dst = io.BytesIO()
    _capture([*prefix, "image", "inspect", digest], dst, MAX_META, 30)
    rows = json.load(dst)
    _need(len(rows) == 1 and rows[0]["Id"] == digest, "daemon immutable image mismatch")
    return rows[0]


def _save(prefix: list[str], digest: str, dst: BinaryIO, limit: int) -> None:
    _capture([*prefix, "image", "save", digest], dst, limit, 600)


def _members(tar: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    found = {}
    for i, item in enumerate(tar):
        _need(i < 2048 and item.name not in found, "ambiguous or oversized image archive")
        _need(item.isdir() or item.type in (tarfile.REGTYPE, tarfile.AREGTYPE), "nonregular member")
        found[item.name] = item
    return found


def _source(tar, members, name):
    item = members.get(name)
    _need(item and item.isfile(), "missing regular image member")
    stream = tar.extractfile(item)
    if stream is None:
        raise ImageError("unreadable image member")
    return stream


def _metadata(tar, members, name):
    with _source(tar, members, name) as f:
        data = f.read(MAX_META + 1)
    _need(len(data) <= MAX_META, "oversize image metadata")
    return data


def _doc(tar, members, digest):
    data = _metadata(tar, members, _blob(digest))
    _need(_digest(data) == digest, "invalid OCI metadata digest")
    return json.loads(data)


def _bind(tar, members, old_id, cfg_id, layers):
    # Classic Docker uses the config digest as .Id. Containerd Docker uses the
    # manifest or an index digest. Select exactly one locally saved config chain.
    if cfg_id == old_id:
        return
    obj = _doc(tar, members, old_id)
    if "manifests" in obj:
        candidates = []
        for ref in obj["manifests"]:
            name = _blob(ref["digest"])
            if name in members:
                candidate = _doc(tar, members, ref["digest"])
                if candidate.get("config", {}).get("digest") == cfg_id:
                    candidates.append(candidate)
        _need(len(candidates) == 1, "ambiguous platform manifest")
        obj = candidates[0]
    _need(obj["config"]["digest"] == cfg_id, "old image does not bind saved config")
    _need([_blob(d["digest"]) for d in obj["layers"]] == layers, "old manifest layer mismatch")


def _hash_stream(f, limit):
    h = hashlib.sha256()
    count = 0
    while data := f.read(BLOCK):
        count += len(data)
        _need(count <= limit, "image layer exceeds expanded budget")
        h.update(data)
    return "sha256:" + h.hexdigest(), count


def _derive(src: BinaryIO, dst: BinaryIO, old: dict, js: bytes) -> tuple[str, str, list[str]]:
    layer = _layer(js)
    last = _digest(layer)
    with (
        tarfile.open(fileobj=src, mode="r:") as inp,
        tarfile.open(fileobj=dst, mode="w", format=tarfile.USTAR_FORMAT) as out,
    ):
        members = _members(inp)
        rows = json.loads(_metadata(inp, members, "manifest.json"))
        _need(isinstance(rows, list) and len(rows) == 1, "not a single saved image")
        row = rows[0]
        paths = row["Layers"]
        data = _metadata(inp, members, row["Config"])
        cfg_id = _digest(data)
        _bind(inp, members, old["Id"], cfg_id, paths)
        cfg = json.loads(data)
        root = old["RootFS"]
        ids = root["Layers"]
        _need(root["Type"] == "layers" and cfg["rootfs"]["type"] == "layers", "invalid rootfs")
        _need(
            isinstance(ids, list)
            and 0 < len(ids) == len(paths) <= 128
            and ids == cfg["rootfs"]["diff_ids"]
            and all(_id(x) for x in ids),
            "old rootfs mismatch",
        )
        descriptors = []
        written = set()
        budget = MAX_EXPANDED
        for path, expected in zip(paths, ids, strict=True):
            with _source(inp, members, path) as f:
                gz = f.read(2) == b"\x1f\x8b"
                f.seek(0)
                with ExitStack() as stack:
                    body = stack.enter_context(gzip.GzipFile(fileobj=f)) if gz else f
                    digest, n = _hash_stream(body, budget)
                _need(digest == expected, "saved layer differs from pinned diff ID")
                budget -= n
                f.seek(0)
                encoded, size = _hash_stream(f, MAX_ARCHIVE) if gz else (digest, n)
                if path.startswith("blobs/sha256/"):
                    _need(path == _blob(encoded), "invalid saved blob digest")
                descriptors.append(_desc(encoded, size, "layer.v1.tar" + ("+gzip" if gz else "")))
                if encoded not in written:
                    f.seek(0)
                    _file(out, _blob(encoded), size, f)
                    written.add(encoded)
        _need(last not in written, "UI layer already present")
        _put(out, _blob(last), layer)
        descriptors.append(_desc(last, len(layer), "layer.v1.tar"))
        # Only these two structural records change; runtime config is copied verbatim as JSON.
        cfg["rootfs"]["diff_ids"].append(last)
        cfg.setdefault("history", []).append({"created_by": "ear: verified UI file replacement"})
        config = _json(cfg)
        new_cfg = _digest(config)
        manifest = _json(
            {
                "schemaVersion": 2,
                "mediaType": OCI + "manifest.v1+json",
                "config": _desc(new_cfg, len(config), "config.v1+json"),
                "layers": descriptors,
            }
        )
        new_manifest = _digest(manifest)
        _put(out, _blob(new_cfg), config)
        _put(out, _blob(new_manifest), manifest)
        _put(out, "oci-layout", _json({"imageLayoutVersion": "1.0.0"}))
        _put(
            out,
            "index.json",
            _json(
                {
                    "schemaVersion": 2,
                    "mediaType": OCI + "index.v1+json",
                    "manifests": [_desc(new_manifest, len(manifest), "manifest.v1+json")],
                }
            ),
        )
        _put(
            out,
            "manifest.json",
            _json(
                [
                    {
                        "Config": _blob(new_cfg),
                        "RepoTags": None,
                        "Layers": [_blob(d["digest"]) for d in descriptors],
                    }
                ]
            ),
        )
    dst.seek(0)
    return new_manifest, new_cfg, [*ids, last]


def _load(prefix: list[str], candidate: BinaryIO) -> None:
    subprocess.run(
        [*prefix, "image", "load", "--quiet"],
        stdin=candidate,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=ENV,
        timeout=600,
        check=True,
    )


def build_image(
    docker: Sequence[str], old_image: str, js: Path, js_sha256: str, *, scratch: Path
) -> str:
    """Load an untagged candidate and return the verified daemon-specific immutable ID.

    `scratch`: private 0700 local directory; holds at most two bounded temporary archives.
    Caller verifies the executable/socket/daemon before and after use (including rollback).
    No global tags, mutable references, inherited Docker context, or business mounts.
    """
    prefix = _prefix(docker)
    _need(_id(old_image), "expected full base image ID")
    payload = _read_js(js, js_sha256)
    s = scratch.lstat()
    _need(
        stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700 and s.st_uid == os.getuid(),
        "scratch must be private",
    )
    old = _inspect(prefix, old_image)
    size = old["Size"]
    _need(type(size) is int and 0 < size <= MAX_ARCHIVE, "base image exceeds budget")
    limit = min(MAX_ARCHIVE, size + max(64 * 1024**2, size // 8))
    _need(shutil.disk_usage(scratch).free >= 2 * limit + RESERVE, "insufficient scratch space")
    with tempfile.TemporaryFile(dir=scratch) as src, tempfile.TemporaryFile(dir=scratch) as dst:
        _save(prefix, old_image, src, limit)
        manifest, config, ids = _derive(src, dst, old, payload)
        actual = os.fstat(dst.fileno()).st_size
        _need(actual <= limit + 2 * MAX_META + MAX_JS + BLOCK, "candidate exceeds budget")
        _need(shutil.disk_usage(scratch).free >= RESERVE, "insufficient reserve for load")
        _load(prefix, dst)
    for image in (manifest, config):
        try:
            candidate = _inspect(prefix, image)
        except subprocess.CalledProcessError:
            continue
        _need(candidate["Config"] == old["Config"], "runtime config changed after load")
        _need(candidate["RootFS"] == {"Type": "layers", "Layers": ids}, "loaded layer mismatch")
        return image
    raise ImageError("loaded candidate not found by its proven identity")
