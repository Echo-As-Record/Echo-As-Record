"""Personal account access to retained device originals, not receipt or processor views."""

import base64
import re
from collections.abc import Awaitable, Callable

from ear_materials import MaterialConflict, MaterialRejected
from ear_materials.originals import CHUNK_SIZE, OriginalRequest, validate_response
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_api.boundary import HEADERS, failure, response

OriginalPort = Callable[[str, OriginalRequest], Awaitable[dict]]
_ROOT = "/v1/materials"
_ITEM = re.compile(
    r"/v1/materials/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(/content|/processing|/records)?"
)


def handles(method: str, path: str) -> bool:
    if path == _ROOT:
        return method == "GET"
    match = _ITEM.fullmatch(path)
    return bool(
        match
        and (
            method == "GET"
            or (method == "HEAD" and match[2] == "/content")
            or (method == "DELETE" and not match[2])
        )
    )


def _range(value: str, size: int) -> tuple[int, int]:
    match = re.fullmatch(r"bytes=([0-9]{0,19})-([0-9]{0,19})", value, re.IGNORECASE)
    if not match or not any(match.groups()):
        raise ValueError
    start = int(match[1]) if match[1] else max(0, size - int(match[2]))
    stop = min(size, int(match[2]) + 1) if all(match.groups()) else size
    if start >= stop:
        raise ValueError
    return start, stop


async def _result(port: OriginalPort, subject: str, request: Request) -> Response:
    path = request.scope["path"]
    query = request.query_params
    if path == _ROOT:
        if len(query.multi_items()) != len(query) or query.keys() - {
            "before",
            "since",
            "until",
            "source",
            "limit",
            "kind",
        }:
            return failure(422, "invalid_input")
        limit = query.get("limit", "25")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit):
            return failure(422, "invalid_input")
        try:
            operation = OriginalRequest(
                op="list",
                kind=query.get("kind"),
                before=query.get("before"),
                since=query.get("since"),
                until=query.get("until"),
                source=query.get("source"),
                limit=int(limit),
            )
        except ValueError:
            return failure(422, "invalid_input")
        return response(validate_response(operation, await port(subject, operation)))
    if query:
        return failure(422, "invalid_input")
    match = _ITEM.fullmatch(path)
    assert match is not None
    identifier = match[1]
    if request.method == "DELETE":
        operation = OriginalRequest(op="delete", id=identifier)
        validate_response(operation, await port(subject, operation))
        return Response(status_code=204, headers=HEADERS)
    operation = OriginalRequest(op="detail", id=identifier)
    item = validate_response(operation, await port(subject, operation))
    if not match[2]:
        return response(item)

    size = item["size"]
    start, stop = 0, size
    headers = {**HEADERS, "Accept-Ranges": "bytes"}
    ranges = (
        request.headers.getlist("range")
        if request.method == "GET" and "if-range" not in request.headers
        else []
    )
    if ranges:
        try:
            if len(ranges) != 1:
                raise ValueError
            start, stop = _range(ranges[0], size)
        except ValueError:
            return Response(
                status_code=416, headers={**headers, "Content-Range": f"bytes */{size}"}
            )
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    headers["Content-Length"] = str(stop - start)
    # Never serve a device-provided active document in the API origin.
    headers["Content-Type"] = (
        item["media_type"]
        if item["media_type"].startswith("audio/")
        else "application/octet-stream"
    )
    if request.method == "HEAD":
        return Response(headers=headers)

    async def read(offset: int) -> bytes:
        chunk = OriginalRequest(
            op="chunk", id=identifier, offset=offset, length=min(stop - offset, CHUNK_SIZE)
        )
        data = validate_response(chunk, await port(subject, chunk))
        return base64.b64decode(data["data"], validate=True)

    first = await read(start)

    async def stream():
        yield first
        for offset in range(start + CHUNK_SIZE, stop, CHUNK_SIZE):
            try:
                yield await read(offset)
            except Exception:
                # Headers are committed; terminate short, never append error data.
                raise RuntimeError("original stream interrupted") from None

    return StreamingResponse(stream(), status_code=206 if ranges else 200, headers=headers)


async def dispatch(
    port: OriginalPort, subject: str, scope: Scope, receive: Receive, send: Send, *, lane: ASGIApp
) -> None:
    try:
        match = _ITEM.fullmatch(scope["path"])
        if match and match[2] in ("/processing", "/records"):
            operation = OriginalRequest(op="detail", id=match[1])
            item = validate_response(operation, await port(subject, operation))
            if item["kind"] != "recording_audio" or item["version"] != 1:
                raise MaterialRejected("unsupported material")
            # The per-account adapter rechecks ownership and reads Storage through
            # its normal ACL. Neither a path parameter nor a header can supply this.
            scope = {**scope, "ear_api.original": item}
            result = None
        else:
            result = await _result(port, subject, Request(scope))
    except MaterialConflict:
        result = failure(409, "material_busy")
    except MaterialRejected:
        result = failure(404, "not_found")
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code == "not_found":
            result = failure(404, "not_found")
        elif code in ("conflict", "busy"):
            result = failure(409, "material_busy")
        else:
            result = failure(503, "materials_unavailable")
    if result is None:
        await lane(scope, receive, send)
    else:
        await result(scope, receive, send)
