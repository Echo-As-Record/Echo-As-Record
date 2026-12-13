"""Bounded source material operations shared by the account API and private transport."""

import base64
from typing import Annotated, Literal, Self

from ear_contracts.source_material import IDENTIFIER, KIND, MAX_MATERIAL_BYTES, Material
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CHUNK_SIZE = 64 * 1024
ReceiptId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
Source = Annotated[str, Field(pattern=IDENTIFIER)]
Kind = Annotated[str, Field(pattern=KIND)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class OriginalScope(_Strict):
    """Trusted retention policy, independent of account/source authorization."""

    prefix: Source | Annotated[tuple[Source, ...], Field(min_length=1, max_length=32)]
    kinds: tuple[Kind, ...] = Field(min_length=1, max_length=128)


# Existing device delivery is the first opt-in. Do not implicitly retain other
# queues, or expose separately archived Context through the originals port.
DEVICE_ORIGINALS = OriginalScope(prefix=("phone:", "desktop:"), kinds=("recording_audio",))


class OriginalRequest(_Strict):
    op: Literal["list", "detail", "chunk", "delete"]
    id: ReceiptId | None = None
    before: ReceiptId | None = None
    source: Source | None = None
    kind: Kind | None = None
    since: str | None = None
    until: str | None = None
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, lt=MAX_MATERIAL_BYTES)
    length: int = Field(default=0, ge=0, le=CHUNK_SIZE)

    @field_validator("since", "until")
    @classmethod
    def timestamp(cls, value: str | None) -> str | None:
        return Material.known_utc(value)

    @model_validator(mode="after")
    def operation(self) -> Self:
        if (self.op == "list") != (self.id is None):
            raise ValueError("invalid original id")
        if self.since and self.until and self.since[:-1] >= self.until[:-1]:
            raise ValueError("invalid time interval")
        if self.op != "list" and (
            self.before or self.source or self.kind or self.limit != 25 or self.since or self.until
        ):
            raise ValueError("unexpected list parameters")
        if self.op == "chunk":
            if not self.length or self.offset + self.length > MAX_MATERIAL_BYTES:
                raise ValueError("invalid original byte range")
        elif self.offset or self.length:
            raise ValueError("unexpected byte range")
        return self


class _Item(_Strict):
    id: ReceiptId
    source: Source
    kind: Kind
    version: int
    media_type: str
    captured_at: str
    ended_at: str | None
    size: int = Field(ge=1, le=MAX_MATERIAL_BYTES)
    state: Literal["accepted", "dispatched"]

    @model_validator(mode="after")
    def metadata(self) -> Self:
        Material(material_id=self.id, **self.model_dump(exclude={"id", "source", "size", "state"}))
        return self


class _Page(_Strict):
    items: list[_Item] = Field(max_length=100)
    next_before: ReceiptId | None


def validate_response(request: OriginalRequest, response: dict) -> dict:
    """Reject excess fields, wrong identities, oversized pages and short reads."""
    if request.op == "list":
        page = _Page.model_validate(response)
        if (
            len(page.items) > request.limit
            or (
                page.next_before is not None
                and (len(page.items) != request.limit or page.next_before != page.items[-1].id)
            )
            or any(request.kind and item.kind != request.kind for item in page.items)
            or any(request.source and item.source != request.source for item in page.items)
            or any(
                request.since and item.captured_at[:-1] < request.since[:-1] for item in page.items
            )
            or any(
                request.until and item.captured_at[:-1] >= request.until[:-1] for item in page.items
            )
        ):
            raise ValueError("invalid original page")
    elif request.op == "detail":
        if _Item.model_validate(response).id != request.id:
            raise ValueError("wrong original")
    elif request.op == "chunk":
        if (
            response.keys() != {"data"}
            or not isinstance(response["data"], str)
            or len(base64.b64decode(response["data"], validate=True)) != request.length
        ):
            raise ValueError("invalid original chunk")
    elif response != {}:
        raise ValueError("invalid deletion response")
    return response
