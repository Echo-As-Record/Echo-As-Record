"""Narrow API connector for the Storage-owned receipt and GPS append transaction."""

from __future__ import annotations

from typing import Annotated, Literal

import httpx
from ear_contracts.base import Id, UtcDatetime
from ear_contracts.location_upload import MAX_POINTS, LocationPoint, LocationUpload
from pydantic import BaseModel, ConfigDict, Field

from ear_api.config import Settings
from ear_api.upstream import GatewayError, Upstream

LOCATION_UPLOADS = "/v1/location-uploads"
CONFIRM = "x-location-upload-confirm"
_STORAGE_PATH = "/v1/location-intake"


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    id: Id
    state: Literal["accepted", "processed"]
    point_count: Annotated[int, Field(strict=True, ge=1, le=MAX_POINTS)]


class Summary(Receipt):
    received_at: UtcDatetime


class Items(BaseModel):
    model_config = Receipt.model_config
    items: Annotated[list[Summary], Field(max_length=25)]


class PointResult(LocationPoint):
    place_label: Annotated[str, Field(min_length=1, max_length=256)] | None


class Detail(Receipt):
    points: Annotated[list[PointResult], Field(max_length=MAX_POINTS)]


class LocationConnection:
    """Only fixed paths, no Storage batch access, redirects, or transport retries."""

    def __init__(self, settings: Settings, upstream: Upstream) -> None:
        if settings.location_upload_storage_token is None:
            raise ValueError("location intake is not configured")
        self._settings = settings
        self._transport = upstream.transport
        self._token = settings.location_upload_storage_token

    def _request(self, path: str, upload: LocationUpload | None = None) -> tuple[dict, int]:
        write = upload is not None
        unknown = (
            "location_admission_unknown_check_receipts" if write else "location_storage_unavailable"
        )
        try:
            with (
                httpx.Client(
                    base_url=self._settings.storage_url,
                    timeout=self._settings.timeout,
                    trust_env=False,
                    follow_redirects=False,
                    transport=self._transport
                    if self._transport is not None
                    else httpx.HTTPTransport(retries=0),
                    headers={"Authorization": "Bearer " + self._token.get_secret_value()},
                ) as client,
                client.stream(
                    "POST" if write else "GET",
                    path,
                    json=upload.model_dump(mode="json") if upload is not None else None,
                ) as result,
            ):
                status = result.status_code
                if write and status == 409:
                    raise GatewayError(409, "location_upload_conflict")
                if status in {401, 403}:
                    raise GatewayError(503, "location_storage_unavailable")
                if (
                    not write
                    and status == 404
                    and Upstream._object(result).get("code") == "not_found"
                ):
                    raise GatewayError(404, "not_found")
                if write and status == 413:
                    raise GatewayError(413, "body_too_large")
                if status not in ({200, 201} if write else {200}):
                    raise GatewayError(503, unknown)
                return Upstream._object(result, maximum=262144), status
        except (httpx.HTTPError, ValueError, TypeError):
            raise GatewayError(503, unknown) from None

    def submit(self, upload: LocationUpload) -> tuple[dict, int]:
        value, status = self._request(_STORAGE_PATH, upload)
        try:
            receipt = Receipt.model_validate(value)
            if (
                receipt.id != upload.id
                or receipt.point_count != len(upload.points)
                or receipt.state != "accepted"
            ):
                raise ValueError
        except ValueError:
            raise GatewayError(503, "location_admission_unknown_check_receipts") from None
        return receipt.model_dump(mode="json"), 202 if status == 201 else 200

    def list(self) -> dict:
        value, _ = self._request(_STORAGE_PATH)
        try:
            return Items.model_validate(value).model_dump(mode="json")
        except ValueError:
            raise GatewayError(503, "location_storage_unavailable") from None

    def detail(self, identifier: str) -> dict:
        value, _ = self._request(f"{_STORAGE_PATH}/{identifier}")
        try:
            detail = Detail.model_validate(value)
            if detail.id != identifier or len(detail.points) != detail.point_count:
                raise ValueError
            candidate = LocationUpload(
                points=tuple(LocationPoint.model_validate(p.projection()) for p in detail.points)
            )
            if candidate.id != identifier:
                raise ValueError
            return detail.model_dump(mode="json")
        except ValueError:
            raise GatewayError(503, "location_storage_unavailable") from None
