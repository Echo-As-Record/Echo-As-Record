"""副作用的边缘：鉴权 Evidence API 与只读、限定范围的原位音频 hash。"""

from __future__ import annotations

import http.client
import json
import os
import re
import stat
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from email.message import Message
from pathlib import Path
from typing import Any, Protocol

from ear_recording_interface.audio_models import FileRef
from ear_recording_interface.files import (
    AUDIO_SUFFIXES as _AUDIO_SUFFIXES,
)
from ear_recording_interface.files import (
    AudioAccessError as AudioAccessError,
)
from ear_recording_interface.files import (
    check_chain as _check_chain,
)
from ear_recording_interface.files import (
    file_signature as _signature,
)
from ear_recording_interface.files import (
    open_directory as _directory,
)
from ear_recording_interface.files import (
    same_file as _same_file,
)
from ear_recording_interface.files import (
    sha256_fd as _sha256_fd,
)
from ear_storage_client import InvalidRequest
from ear_storage_client.wire import load_json
from pydantic import BaseModel, ValidationError

from ear_collect_legacy.ear_api import Capture, CaptureEvidence, CaptureSummary, Embedding
from ear_collect_legacy.selection import InvalidCaptureSelection, validate_capture_id


class SourceUnavailable(Exception):
    """旧 Ear 暂时连不上或返回 5xx，下一轮再试。"""


class SourceProtocolError(Exception):
    def __init__(self) -> None:
        super().__init__("旧 Ear 协议错误；检查响应格式及请求标识一致性")


class EarSource(Protocol):
    def list_captures(self) -> Iterator[CaptureSummary]: ...
    def read_capture(self, capture_id: str) -> CaptureEvidence: ...
    def read_embedding(self, resolution_id: str) -> Embedding: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # 不向任何跳转地址发送 Authorization，连同主机/端口也不例外。
        return None


def _model[M: BaseModel](model: type[M], value: Any) -> M:
    try:
        return model.model_validate(value)
    except ValidationError:
        raise SourceProtocolError() from None


def matched_captures(evidence: CaptureEvidence, capture_id: str) -> list[Capture]:
    captures = evidence.of_type("capture", Capture)
    if evidence.capture_id != capture_id or any(c.capture_id != capture_id for c in captures):
        raise SourceProtocolError()
    return captures


def embedding_document(value: Any, capture_id: str, resolution_id: str) -> Embedding:
    """Bind an embedding response to the requested capture and resolution."""
    ref = value.get("ref") if isinstance(value, dict) else None
    if (
        not isinstance(ref, dict)
        or ref.get("type") != "speaker_resolution"
        or ref.get("id") != resolution_id
        or value.get("capture_id") != capture_id
    ):
        raise SourceProtocolError()
    return _model(Embedding, value)


class HttpEarSource:
    """旧 Ear Evidence API；专属 opener，禁用环境代理和所有重定向。"""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0) -> None:
        try:
            parsed = urllib.parse.urlsplit(base_url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in base_url)
                or any(c in "\r\n" for c in token)
            ):
                raise ValueError
            _ = parsed.port
        except ValueError:
            raise SourceProtocolError() from None
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _get(
        self, path: str, params: dict[str, Any] | None = None, *, max_bytes: int | None = None
    ) -> Any:
        if max_bytes is not None and max_bytes < 1:
            raise SourceProtocolError()
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        try:
            request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
            with self._opener.open(request, timeout=self.timeout) as response:
                if not 200 <= response.status < 300:
                    raise SourceProtocolError()
                if max_bytes is None:
                    return json.load(response)
                raw = response.read(max_bytes + 1)
                if not raw or len(raw) > max_bytes:
                    raise SourceProtocolError()
                try:
                    return load_json(raw)
                except InvalidRequest:
                    raise SourceProtocolError() from None
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code >= 500:
                raise SourceUnavailable("旧 Ear 暂时不可用") from None
            # 保持 401/403/404 等 HTTPError 分类，但丢弃 reason/URL/headers/body。
            raise urllib.error.HTTPError(
                "", code, "旧 Ear HTTP 请求被拒绝", Message(), None
            ) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            raise SourceUnavailable("旧 Ear 暂时不可用") from None
        except (ValueError, http.client.HTTPException):
            raise SourceProtocolError() from None

    def list_captures(self) -> Iterator[CaptureSummary]:
        offset, limit = 0, 100
        while True:
            page = self._get("/api/captures", {"offset": offset, "limit": limit})
            if (
                not isinstance(page, dict)
                or not isinstance(page.get("items"), list)
                or type(page.get("total")) is not int
                or page["total"] < 0
            ):
                raise SourceProtocolError()
            items = page["items"]
            for item in items:
                summary = _model(CaptureSummary, item)
                try:
                    validate_capture_id(summary.capture_id)
                except InvalidCaptureSelection:
                    raise SourceProtocolError() from None
                yield summary
            offset += len(items)
            if not items or offset >= page["total"]:
                return

    def read_capture(self, capture_id: str) -> CaptureEvidence:
        quoted = urllib.parse.quote(validate_capture_id(capture_id), safe="")
        return _model(CaptureEvidence, self._get(f"/api/captures/{quoted}/evidence"))

    def read_embedding(self, resolution_id: str) -> Embedding:
        quoted = urllib.parse.quote(validate_capture_id(resolution_id), safe="")
        return _model(Embedding, self._get(f"/api/evidence/speaker_resolution/{quoted}/embedding"))

    def read_capture_document(
        self, capture_id: str, *, max_bytes: int
    ) -> tuple[dict[str, Any], CaptureEvidence]:
        """Bounded read preserving the wire fields, not a model dump."""
        quoted = urllib.parse.quote(validate_capture_id(capture_id), safe="")
        value = self._get(f"/api/captures/{quoted}/evidence", max_bytes=max_bytes)
        evidence = _model(CaptureEvidence, value)
        try:
            matched_captures(evidence, capture_id)
        except ValueError:
            raise SourceProtocolError() from None
        return value, evidence

    def read_embedding_document(
        self, capture_id: str, resolution_id: str, *, max_bytes: int
    ) -> dict[str, Any]:
        quoted = urllib.parse.quote(validate_capture_id(resolution_id), safe="")
        value = self._get(
            f"/api/evidence/speaker_resolution/{quoted}/embedding", max_bytes=max_bytes
        )
        embedding_document(value, capture_id, resolution_id)
        return value


class AudioLocator(Protocol):
    def locate(self, capture: Capture) -> FileRef | None: ...


def _safe_component(value: str) -> bool:
    try:
        validate_capture_id(value)
    except InvalidCaptureSelection:
        return False
    return not any(c in "*?[]" for c in value)


class InboxAudioLocator:
    """固定深度 inbox/brain/实例/手机日期/collection/时间__组/音频。

    POSIX dir_fd + O_NOFOLLOW 必需，不支持时 fail closed。根路径各级也禁止 symlink/..。
    部署必须是可信的只读视图：不保证抵抗挂载替换或目录被并发搬出根，返回的路径引用
    也不是永久文件句柄。媒体类型/扩展名白名单不是音频解码器；仍须大小和完整 hash 匹配。
    """

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root

    def locate(self, capture: Capture) -> FileRef | None:
        expected = capture.audio_ref
        suffixes = _AUDIO_SUFFIXES.get(expected.media_type)
        if (
            not _safe_component(capture.instance_id)
            or not _safe_component(capture.group_id)
            or ".." in self.data_root.parts
            or not suffixes
            or expected.size_bytes < 0
            or re.fullmatch(r"[0-9a-f]{64}", expected.sha256) is None
            or not hasattr(os, "O_NOFOLLOW")
            or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd
            or os.stat not in os.supports_dir_fd
            or os.stat not in os.supports_follow_symlinks
            or os.listdir not in os.supports_fd
        ):
            raise AudioAccessError()
        try:
            with ExitStack() as stack:
                chain: list[tuple[int | None, str, int]] = []
                # 不 resolve（会跟随链接），从文件系统根逐级 no-follow。
                root = self.data_root.absolute()
                fd = stack.enter_context(_directory(root.anchor, chain=chain))
                for part in (*root.parts[1:], "inbox", "brain", capture.instance_id):
                    if fd is None:
                        return None
                    fd = stack.enter_context(_directory(part, fd, chain))
                if fd is None:
                    return None
                prefix = Path("inbox", "brain", capture.instance_id)
                return self._walk(fd, prefix, capture, suffixes, chain=chain, depth=0)
        except OSError:
            # 路径、文件名及 OS 错误正文不进入日志；不转为正常成功。
            raise AudioAccessError() from None

    def _walk(
        self,
        fd: int,
        relative: Path,
        capture: Capture,
        suffixes: frozenset[str],
        *,
        chain: list[tuple[int | None, str, int]],
        depth: int,
    ) -> FileRef | None:
        _check_chain(chain)
        names = sorted(os.listdir(fd))
        _check_chain(chain)
        for name in names:
            if not _safe_component(name):
                continue
            if depth == 2 and not name.endswith("__" + capture.group_id):
                continue
            if depth == 3:
                if Path(name).suffix.lower() not in suffixes:
                    continue
                if self._matches(fd, name, capture, check=lambda: _check_chain(chain)):
                    return FileRef(
                        path=(relative / name).as_posix(),
                        sha256=capture.audio_ref.sha256,
                        size=capture.audio_ref.size_bytes,
                    )
            else:
                with _directory(name, fd, chain) as child:
                    if child is not None:
                        found = self._walk(
                            child, relative / name, capture, suffixes, chain=chain, depth=depth + 1
                        )
                        if found is not None:
                            return found
        return None

    @staticmethod
    def _matches(parent: int, name: str, capture: Capture, *, check: Callable[[], None]) -> bool:
        expected = capture.audio_ref
        try:
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1
                or before.st_size != expected.size_bytes
            ):
                return False
            # NONBLOCK 防止预检后被换成 FIFO 而挂死；打开后仍先 fstat 再读字节。
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                opened = os.fstat(fd)
                check()
                if not _same_file(before, opened) or _signature(before) != _signature(opened):
                    return False
                digest = _sha256_fd(fd, expected.size_bytes)
                after = os.fstat(fd)
                check()
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                return digest == expected.sha256 and _signature(opened) == _signature(
                    after
                ) == _signature(current)
            finally:
                os.close(fd)
        except (FileNotFoundError, NotADirectoryError):
            return False
