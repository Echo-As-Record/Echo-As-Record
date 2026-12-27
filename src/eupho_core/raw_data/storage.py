"""原件先持久化，数据库后提交。只有数据库中已提交的行对查询可见。"""

import hashlib
import os
import stat
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO
from uuid import UUID

from psycopg import Connection
from psycopg.rows import DictRow

from ..admin_settings import read_settings
from ..database import Database, sync_directory
from ..http.errors import CONTENT_TOO_LARGE, NOT_FOUND, ApiError, ErrorDefinition
from ..records.base import insert_base
from .models import Capture, RawData, Receipt

SIZE_MISMATCH = ErrorDefinition("file-size-mismatch", "文件大小与声明不符", 422)
HASH_MISMATCH = ErrorDefinition("sha256-mismatch", "文件摘要与声明不符", 422)
CONFLICT = ErrorDefinition("raw-data-conflict", "原始数据与已有副本冲突", 409)
UNAVAILABLE = ErrorDefinition("stored-file-unavailable", "已存原件不可用", 500)


def get_record(db: Database, user_id: int, raw_id: UUID) -> RawData:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM raw_data WHERE user_id = %s AND id = %s", (user_id, raw_id)
        ).fetchone()
    if row is None:
        raise ApiError(NOT_FOUND)
    return RawData.model_validate(row)


def _path(db: Database, record: RawData) -> Path:
    # 目录由管理员独占管理。客户端文件名永不参与寻址。
    return db.directory / f"{record.user_id}-{record.id}"


def _open_readonly(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


@contextmanager
def verified_file(db: Database, record: RawData) -> Generator[IO[bytes]]:
    # 校验和下载始终使用同一个已打开的文件，路径变化也不会读到另一份内容。
    db.check_directory()
    try:
        with open(_path(db, record), "rb", opener=_open_readonly) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != record.file_size_bytes:
                raise ApiError(UNAVAILABLE)
            if hashlib.file_digest(stream, "sha256").hexdigest() != record.sha256:
                raise ApiError(UNAVAILABLE)
            stream.seek(0)
            yield stream
    except OSError:
        raise ApiError(UNAVAILABLE) from None


def _stage(source: IO[bytes], target: IO[bytes], data: Capture, limit: int) -> None:
    size = 0
    digest = hashlib.sha256()
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > limit:
            raise ApiError(CONTENT_TOO_LARGE)
        digest.update(chunk)
        target.write(chunk)
    if size != data.file_size_bytes:
        raise ApiError(SIZE_MISMATCH)
    if digest.hexdigest() != data.sha256:
        raise ApiError(HASH_MISMATCH)
    target.flush()
    os.fsync(target.fileno())


def save(
    db: Database,
    user_id: int,
    data: Capture,
    source: IO[bytes],
    *,
    max_upload_bytes: int | None = None,
    on_create: Callable[[Connection[DictRow], RawData], None] | None = None,
) -> tuple[Receipt, bool]:
    # HTTP 入口传入读流前的快照；直接收件时在这里取一次。
    if max_upload_bytes is None:
        max_upload_bytes = read_settings(db).max_upload_bytes
    # 不把客户端上传时间或临时文件复制时间放进数据库事务。
    db.check_directory()
    with NamedTemporaryFile(dir=db.directory, prefix=".incoming-") as temp:
        _stage(source, temp.file, data, max_upload_bytes)
        values = data.model_dump()
        with db.connect() as conn:
            # 主键使同账号、同 ID 的并发上传在这里排队，不以先查后写判重。
            row = conn.execute(
                """INSERT INTO raw_data (
                    user_id, id, type, source_type, source_id, capture_device_id,
                    started_at, ended_at, timezone, file_name, media_type, format,
                    file_size_bytes, sha256, capture_note
                ) VALUES (
                    %(user_id)s, %(id)s, %(type)s, %(source_type)s, %(source_id)s, %(capture_device_id)s,
                    %(started_at)s, %(ended_at)s, %(timezone)s, %(file_name)s, %(media_type)s, %(format)s,
                    %(file_size_bytes)s, %(sha256)s, %(capture_note)s
                ) ON CONFLICT (user_id, id) DO NOTHING RETURNING *""",
                {**values, "user_id": user_id},
            ).fetchone()
            created = row is not None
            if row is not None:
                record = RawData.model_validate(row)
                # 仅创建者写入基础记录。重试不修改记录，也不复活已删除的记录。
                insert_base(conn, record)
                if on_create is not None:
                    on_create(conn, record)
                # 硬链接原子发布且不覆盖。异常退出若留下无记录的文件，只接受完整相同的内容。
                try:
                    os.link(temp.name, _path(db, record))
                except FileExistsError:
                    with verified_file(db, record):
                        pass
                sync_directory(db.directory)
            else:
                row = conn.execute(
                    "SELECT * FROM raw_data WHERE user_id = %s AND id = %s",
                    (user_id, data.id),
                ).fetchone()
                record = RawData.model_validate(row)
                if record.model_dump(exclude={"user_id", "uploaded_at"}) != values:
                    raise ApiError(CONFLICT)
                with verified_file(db, record):
                    pass
            db.check_directory()
            receipt = Receipt.model_validate(row)
        # 走到这里 PostgreSQL 已确认 COMMIT；结果未知时也绝不删除正式文件。
        return receipt, created
