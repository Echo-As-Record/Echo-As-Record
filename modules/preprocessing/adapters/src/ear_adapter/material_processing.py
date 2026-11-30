"""Built-in destinations: native recording queue and source-scoped GPS records."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from ear_contracts import NewRawRecord, Source
from ear_contracts.location_upload import MAX_BYTES, LocationUpload
from ear_contracts.native_audio import deterministic_id
from ear_materials import Delivery, Inbox, InvalidPayload, MaterialUnavailable
from ear_storage_client import AppendRaw, Context, InvalidRequest, Query, StorageClient
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.wire import load_json

from ear_adapter.recording_intake import IntakeInvalid, RecordingIntake

AUDIO = "recording_audio"
GPS = "gps_points"
_CHANNEL = "material_gps"
_VERSION = "material-gps/1"


def enqueue_audio(intake: RecordingIntake, job: Delivery, stream: BinaryIO) -> None:
    material = job.material
    if (material.kind, material.version) != (AUDIO, 1):
        raise MaterialUnavailable("recording worker cannot consume this route")
    identity = f"source-material-v1:{job.id}"
    try:
        intake.accept(
            stream,
            source="source_material",
            source_id=identity,
            started_at=material.captured_at,
            ended_at=material.ended_at,
            media_type=material.media_type,
        )
    except IntakeInvalid:
        raise InvalidPayload("invalid recording material") from None


def publish_gps(storage: StorageClient, job: Delivery, stream: BinaryIO) -> None:
    material = job.material
    if (material.kind, material.version) != (GPS, 1):
        raise MaterialUnavailable("location worker cannot consume this route")
    try:
        data = stream.read(MAX_BYTES + 1)
        if material.media_type != "application/json" or len(data) > MAX_BYTES:
            raise ValueError
        upload = LocationUpload.model_validate(load_json(data))
        start = datetime.fromisoformat(material.captured_at)
        end = datetime.fromisoformat(material.ended_at) if material.ended_at else None
        first, last = min(p.at for p in upload.points), max(p.at for p in upload.points)
        if first != start or (end is None and last != first) or (end is not None and last != end):
            raise ValueError
    except (InvalidRequest, ValueError):
        raise InvalidPayload("invalid GPS material") from None

    # Source identity is server-derived; overlapping/reordered batches from one device
    # cannot duplicate a point, and equal measurements from different sources stay separate.
    source = Source(device=job.source, channel=_CHANNEL, user="default")
    ops = []
    for point in sorted(upload.points, key=lambda p: p.key):
        key = hashlib.sha256(f"{job.source}\n{point.key}".encode()).hexdigest()
        ops.append(
            AppendRaw(
                NewRawRecord(
                    id=deterministic_id(point.at, "gps_point", _VERSION, key),
                    source=source,
                    data_type="gps_point",
                    event_start=point.at,
                    event_end=point.at,
                    adapter_version=_VERSION,
                    dedup_key=key,
                    payload={
                        **point.projection(),
                        "latitude": point.latitude or 0.0,
                        "longitude": point.longitude or 0.0,
                        "accuracy_m": None,
                    },
                )
            )
        )
    context = Context.system()
    if isinstance(storage, RemoteStorageClient):
        request_id = deterministic_id(start, "gps_point", _VERSION, job.id)
        result = storage.write(ops, context, request_id=request_id)
    else:
        result = storage.write(ops, context)
    if result.conflict is not None:
        raise MaterialUnavailable("GPS write conflict; operator review required")


def main() -> int:
    parser = argparse.ArgumentParser(prog="ear-material-dispatch", description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Private materials inbox")
    parser.add_argument("--target", required=True, help="Pinned target name in route policy")
    parser.add_argument("--kind", choices=(AUDIO, GPS), required=True)
    parser.add_argument("--recording-root", type=Path, help="Existing native recording intake")
    args = parser.parse_args()
    handler: Callable[[Delivery, BinaryIO], None]
    client: RemoteStorageClient | None = None
    try:
        if args.kind == AUDIO:
            if args.recording_root is None:
                parser.error("recording destination requires --recording-root")
            recording = RecordingIntake(args.recording_root)

            def audio(job: Delivery, stream: BinaryIO) -> None:
                enqueue_audio(recording, job, stream)

            handler = audio
        else:
            if args.recording_root is not None:
                parser.error("GPS destination does not use --recording-root")
            url = os.environ.get("EAR_MATERIAL_GPS_STORAGE_URL", "")
            token = os.environ.get("EAR_MATERIAL_GPS_STORAGE_TOKEN", "")
            endpoint = urlsplit(url)
            if (
                endpoint.scheme != "https"
                and not (endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1"})
            ) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
                parser.error("GPS requires a protected Storage origin and adapter token")
            storage = client = RemoteStorageClient(token, url, module="adapter")
            storage.query(Query("gps_point", limit=1))

            def gps(job: Delivery, stream: BinaryIO) -> None:
                publish_gps(storage, job, stream)

            handler = gps
        state = Inbox(args.root).deliver_once(args.target, handler)
    except Exception:
        # No payload, exception body, endpoint, private paths, or credential values in logs.
        print("material_dispatch_unavailable", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()
    print(json.dumps({"state": state}))
    return 0 if state in {"dispatched", "idle"} else 1
