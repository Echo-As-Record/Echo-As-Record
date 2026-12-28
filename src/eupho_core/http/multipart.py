"""共用的单份 UTF-8 元数据 + 单文件表单；调用方负责关闭成功的表单。"""

from fastapi import Request
from python_multipart.multipart import parse_options_header
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser

from .errors import BAD_REQUEST, CONTENT_TOO_LARGE, UNSUPPORTED_MEDIA_TYPE, ApiError


class _UploadParser(MultiPartParser):
    # Starlette 默认对非法 UTF-8 回退到 Latin-1，会悄悄改变业务字段。
    complete = False
    header_bytes = 0
    file_bytes = 0

    def __init__(
        self, request: Request, max_upload_bytes: int, max_metadata: int
    ) -> None:
        super().__init__(
            request.headers,
            request.stream(),
            max_fields=1,
            max_files=1,
            max_part_size=max_metadata,
        )
        self.max_upload_bytes = max_upload_bytes

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        part = self._current_part
        if part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > self.max_upload_bytes:
                raise ApiError(CONTENT_TOO_LARGE)
        elif len(part.data) + end - start > self.max_part_size:
            raise ApiError(CONTENT_TOO_LARGE)
        super().on_part_data(data, start, end)

    def on_part_end(self) -> None:
        part = self._current_part
        if part.file is None:
            self.items.append((part.field_name, part.data.decode("utf-8")))
        else:
            super().on_part_end()

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_headers(end - start)
        super().on_header_field(data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_headers(end - start)
        super().on_header_value(data, start, end)

    def _count_headers(self, size: int) -> None:
        self.header_bytes += size
        if self.header_bytes > 16384:
            raise ApiError(CONTENT_TOO_LARGE)

    def on_end(self) -> None:
        self.complete = True

    async def parse(self) -> FormData:
        try:
            form = await super().parse()
            if not self.complete:
                raise ApiError(BAD_REQUEST)
            return form
        except BaseException:
            # 超限、中途取消或尚未触发 on_end 时，未完成的文件不在 form 中。
            for stream in self._files_to_close_on_error:
                stream.close()
            raise


async def parse_form(
    request: Request, max_upload_bytes: int, max_metadata: int = 65536
) -> FormData:
    content_type, params = parse_options_header(request.headers.get("content-type"))
    if content_type.lower() != b"multipart/form-data":
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    if (
        not 1 <= len(params.get(b"boundary", b"")) <= 70
        or params.get(b"charset", b"utf-8").lower() != b"utf-8"
    ):
        raise ApiError(BAD_REQUEST)
    parser = _UploadParser(request, max_upload_bytes, max_metadata)
    try:
        return await parser.parse()
    except MultiPartException, ValueError:
        raise ApiError(BAD_REQUEST) from None
