"""Official applications: a release-pinned, data-only ZIP envelope around a pure Python wheel.

Installation never runs a build backend or dependency resolver. This deliberately
small format supports flat Web assets and one namespace per wheel. Only the
reviewed activity application can carry a second, internal worker wheel.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass

from ear_module_sdk.module_contract import InternalManifest, ModuleManifest

from ear_api.application_policy import (
    ACTIVITY_APP,
    ACTIVITY_NAMESPACE,
    ACTIVITY_SERVICES,
    ACTIVITY_TOOL,
)
from ear_api.models import load_json_object
from ear_api.module_web_paths import ASSET_BASENAME, MODULE_ID

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Worker:
    manifest: InternalManifest
    wheel: bytes
    provider: str


@dataclass(frozen=True)
class Package:
    identifier: str
    version: str
    assets: dict[str, bytes]
    wheel: bytes
    provider: str
    worker: Worker | None = None


def archive(files: dict[str, bytes]) -> bytes:
    """Canonical stored entries: no timestamp, compression or host mode variability."""
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", allowZip64=False) as z:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100444 << 16
            z.writestr(entry, data)
    return result.getvalue()


def _files(blob: bytes) -> dict[str, bytes]:
    if not 0 < len(blob) <= MAX_ARCHIVE_BYTES:
        raise ValueError("invalid archive size")
    files: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            if len(z.filelist) > 128 or sum(f.file_size for f in z.filelist) > MAX_ARCHIVE_BYTES:
                raise ValueError("application too large")
            for info in z.filelist:
                name = info.filename
                if (
                    name in files
                    or info.compress_type != zipfile.ZIP_STORED
                    or info.flag_bits
                    or info.file_size != info.compress_size
                    or info.file_size == 0
                    or not re.fullmatch(r"[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_.-]+)*", name)
                    or {".", ".."} & set(name.split("/"))
                ):
                    raise ValueError("invalid application member")
                files[name] = z.read(info)
    except (zipfile.BadZipFile, RuntimeError, OSError, EOFError) as exc:
        raise ValueError("invalid application archive") from exc
    if archive(files) != blob:
        raise ValueError("noncanonical application archive")
    return files


def integrity(files: dict[str, bytes]) -> bytes:
    digests = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
    version = 2 if "worker/manifest.json" in files else 1
    return json.dumps({"format": version, "files": digests}, sort_keys=True).encode()


def wheel_record(files: dict[str, bytes], record: str) -> bytes:
    lines = []
    for key, data in sorted(files.items()):
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        lines.append(f"{key},sha256={digest},{len(data)}\n")
    return ("".join(lines) + f"{record},,\n").encode()


def _provider(wheel: bytes, identifier: str, version: str, ns: str) -> str:
    files = _files(wheel)
    meta = f"{ns}-{version}.dist-info"
    record = f"{meta}/RECORD"
    inventory = files.pop(record, None)
    if inventory != wheel_record(files, record):
        raise ValueError("invalid wheel inventory")
    entry = files.pop(f"{meta}/entry_points.txt", b"")
    match = re.fullmatch(
        rf"\[ear\.builtin\.v1\]\n{identifier} = ({ns}\.([a-z][a-z0-9_]*))\n", entry.decode()
    )
    metadata = files.pop(f"{meta}/METADATA", b"").decode().splitlines()
    tags = files.pop(f"{meta}/WHEEL", b"").decode().splitlines()
    if (
        not match
        or f"{ns}/{match[2]}.py" not in files
        or f"{ns}/__init__.py" not in files
        or f"Name: {ns.replace('_', '-')}" not in metadata
        or f"Version: {version}" not in metadata
        or "Root-Is-Purelib: true" not in tags
        or "Tag: py3-none-any" not in tags
        or any(not re.fullmatch(rf"{ns}/[a-z_][a-z0-9_]*\.py", path) for path in files)
    ):
        raise ValueError("invalid official application wheel")
    return match[1]


def _worker(files: dict[str, bytes], version: str) -> Worker:
    raw = files.pop("worker/manifest.json", b"")
    m = InternalManifest.model_validate(load_json_object(raw, max_bytes=16384, authority=False))
    bindings = m.bindings
    if (
        m.metadata.id != ACTIVITY_TOOL
        or m.metadata.version != version
        or m.metadata.category != "extraction"
        or m.requests
        or m.requires
        or m.config
        or not bindings
        or [(s.name, s.version) for s in bindings.provides] != [("ui.manual_extract", 1)]
        or any(s.optional for s in bindings.requires)
        or {s.name: s.version for s in bindings.requires} != ACTIVITY_SERVICES
    ):
        raise ValueError("unsupported application worker contract")
    wheel = files.pop(f"worker/{ACTIVITY_NAMESPACE}-{version}-py3-none-any.whl", b"")
    provider = _provider(wheel, ACTIVITY_TOOL, version, ACTIVITY_NAMESPACE)
    if provider != f"{ACTIVITY_NAMESPACE}.portable":
        raise ValueError("unexpected application worker adapter")
    return Worker(m, wheel, provider)


def load(blob: bytes, expected_sha256: str) -> Package:
    if len(blob) > MAX_ARCHIVE_BYTES or hashlib.sha256(blob).hexdigest() != expected_sha256:
        raise ValueError("unapproved application digest")
    files = _files(blob)
    checksums = files.pop("integrity.json", None)
    if checksums != integrity(files):
        raise ValueError("invalid application inventory")
    raw = files.pop("manifest.json", b"")
    m = ModuleManifest.model_validate(load_json_object(raw, max_bytes=16384, authority=False))
    name, version = m.metadata.id, m.metadata.version
    front = m.frontend
    if (
        m.api_version != 2
        or m.metadata.category != "application"
        or not re.fullmatch(MODULE_ID, name)
        or not version
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or not front
        or not front.view_id
        or not front.assets
        or front.settings
        or not m.contract
        or not m.bindings
        or not m.bindings.requires
        or m.bindings.provides
        or any(not dep.name.startswith("query.") for dep in m.bindings.requires)
    ):
        raise ValueError("unsupported official application contract")
    wheel = files.pop(f"backend/ear_{name}-{version}-py3-none-any.whl", b"")
    worker = _worker(files, version) if name == ACTIVITY_APP else None
    if set(files) != {f"web/{leaf}" for leaf in front.assets} or any(
        not re.fullmatch(ASSET_BASENAME, leaf) or len(files["web/" + leaf]) > 1024 * 1024
        for leaf in front.assets
    ):
        raise ValueError("invalid application resources")
    assets = {leaf: files["web/" + leaf] for leaf in front.assets}
    return Package(
        name,
        version,
        {"manifest.json": raw, **assets},
        wheel,
        _provider(wheel, name, version, f"ear_{name}"),
        worker,
    )
