"""Publish source-scoped GPS materials to Storage."""

import hashlib
import os
import re
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

from ear_contract_primitives.ids import deterministic_id
from ear_contracts.sequential import NewSequentialRecord
from ear_location_contracts.location_upload import MAX_BYTES, LocationUpload
from ear_materials import Delivery, Inbox, InvalidPayload, MaterialUnavailable
from ear_storage_client import AppendRaw, Context, InvalidRequest, Query, StorageClient
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.wire import load_json

GPS = "gps_points"
_PROCESSOR = "material-gps"
_PROCESSOR_VERSION = "1"
_VERSION = f"{_PROCESSOR}/{_PROCESSOR_VERSION}"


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
    ops = []
    for point in sorted(upload.points, key=lambda p: p.key):
        key = hashlib.sha256(f"{job.source}\n{point.key}".encode()).hexdigest()
        ops.append(
            AppendRaw(
                NewSequentialRecord(
                    id=deterministic_id(point.at, "gps_point", _VERSION, key),
                    collection_channel_id=job.source,
                    data_type="gps_point",
                    event_start=point.at,
                    event_end=point.at,
                    preprocessor_id=_PROCESSOR,
                    preprocessor_version=_PROCESSOR_VERSION,
                    dedup_key=point.key,
                    display_text=(
                        f"定位：纬度 {point.latitude or 0.0}°，经度 {point.longitude or 0.0}°。"
                    ),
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


def storage_settings() -> tuple[str, str]:
    url = os.environ.get("EAR_MATERIAL_GPS_STORAGE_URL", "")
    token = os.environ.get("EAR_MATERIAL_GPS_STORAGE_TOKEN", "")
    endpoint = urlsplit(url)
    if (
        endpoint.scheme != "https"
        and not (endpoint.scheme == "http" and endpoint.hostname in {"127.0.0.1", "::1"})
    ) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("GPS requires a protected Storage origin and adapter token")
    return url, token


def dispatch(root: Path, target: str, url: str, token: str) -> str:
    storage = RemoteStorageClient(token, url, module="adapter")
    try:
        storage.query(Query("gps_point", limit=1))

        def gps(job: Delivery, stream: BinaryIO) -> None:
            publish_gps(storage, job, stream)

        return Inbox(root).deliver_once(target, gps)
    finally:
        storage.close()
