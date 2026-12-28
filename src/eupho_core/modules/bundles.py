"""校验 App 静态资源。只读归档，不向 Core 文件系统解压。"""

import asyncio
import io
import re
import stat
import struct
import unicodedata
import zipfile
import zlib

from src.tenon_rpc import Link

from ..gateway.transfer import offer, receive
from .description import Application

APP_VERSION = "3.0"
MAX_FILES = 4096
MAX_TOTAL = 128 * 1024 * 1024
MAX_FILE = 32 * 1024 * 1024


def _paths(entries: list[zipfile.ZipInfo]) -> None:
    seen: set[str] = set()
    files: set[str] = set()
    directories: set[str] = set()
    total = 0
    for entry in entries:
        name = entry.orig_filename
        directory = entry.is_dir()
        parts = name.removesuffix("/").split("/")
        mode = stat.S_IFMT(entry.external_attr >> 16)
        if any(
            re.fullmatch(
                r"con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]",
                part.partition(".")[0].rstrip().casefold(),
            )
            for part in parts
        ):
            raise ValueError("reserved device name")
        if (
            name != entry.filename
            or len(name.encode()) > 512
            or any(
                part in ("", ".", "..") or part.endswith((" ", ".")) for part in parts
            )
            or any(c in '\\:*?"<>|' or ord(c) < 32 for c in name)
            or (not name.isascii() and not entry.flag_bits & 0x800)
            or entry.flag_bits & ~0x80E
            or entry.external_attr & 0x400
            or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or (directory and entry.file_size)
            or entry.file_size > MAX_FILE
        ):
            raise ValueError("unsupported ZIP entry")
        total += entry.file_size
        if total > MAX_TOTAL:
            raise ValueError("oversized ZIP")
        key = unicodedata.normalize("NFC", name.removesuffix("/")).casefold()
        if key in seen or (not directory and key in directories):
            raise ValueError("colliding resource names")
        seen.add(key)
        prefix = ""
        for part in key.split("/")[:-1]:
            prefix = prefix + "/" + part if prefix else part
            if prefix in files:
                raise ValueError("resource used as directory")
            directories.add(prefix)
        if not directory:
            files.add(key)


def validate_bundle(data: bytes) -> None:
    # 在为每个条目分配 ZipInfo 之前先限制中央目录大小。
    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if (
        len(data) > MAX_FILE
        or end < 0
        or len(data) - end < 22
        or not data.startswith(b"PK\x03\x04")
    ):
        raise ValueError("missing ZIP directory")
    disk, other, local, count, size, offset, comment = struct.unpack_from(
        "<4H2LH", data, end + 4
    )
    if (
        disk
        or other
        or count != local
        or not 1 <= count <= MAX_FILES
        or size + offset != end
        or end + 22 + comment != len(data)
        or size > 4 * 1024 * 1024
    ):
        raise ValueError("invalid ZIP directory")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) != count or not any(
                i.filename == "index.html" and i.file_size > 0 for i in entries
            ):
                raise ValueError("missing entry point")
            _paths(entries)
            for entry in entries:
                # ZipExtFile 会按声明长度截断，另核对原始压缩流的实际结尾。
                with archive.open(entry):
                    pass  # zipfile 校验本地文件名和区段重叠。
                pos = entry.header_offset
                if struct.unpack_from("<HH", data, pos + 6) != (
                    entry.flag_bits,
                    entry.compress_type,
                ):
                    raise ValueError("inconsistent local header")
                if not entry.flag_bits & 8 and struct.unpack_from(
                    "<III", data, pos + 14
                ) != (entry.CRC, entry.compress_size, entry.file_size):
                    raise ValueError("inconsistent local sizes")
                start = pos + 30 + sum(struct.unpack_from("<HH", data, pos + 26))
                block = memoryview(data)[start : start + entry.compress_size]
                if entry.compress_type == zipfile.ZIP_STORED:
                    valid = (
                        len(block) == entry.file_size and zlib.crc32(block) == entry.CRC
                    )
                else:
                    stream = zlib.decompressobj(-15)
                    payload = stream.decompress(block, entry.file_size + 1)
                    valid = (
                        stream.eof
                        and not stream.unused_data
                        and len(payload) == entry.file_size
                        and zlib.crc32(payload) == entry.CRC
                    )
                if not valid:
                    raise ValueError("invalid ZIP data")
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        NotImplementedError,
        RuntimeError,
        OSError,
        EOFError,
        struct.error,
        zlib.error,
    ) as exc:
        raise ValueError("invalid ZIP") from exc


async def load_bundles(link: Link, app: Application) -> None:
    binding = app.binding
    for entry, info in app.description.frontend.items():
        async with asyncio.timeout(30), offer(link, binding.id, "receive") as pipe:
            reply = await link.call(
                binding.id,
                "get_frontend",
                {"entry": entry, "pipe_id": pipe.pipe_id},
                target=("eupho.app", binding.provider, APP_VERSION),
                timeout_ms=5000,
            )
            if set(reply) != {"accepted"} or reply["accepted"] is not True:
                raise ValueError("frontend not accepted")
            raw = await receive(pipe, info.size, info.sha256)
        await asyncio.to_thread(validate_bundle, raw)
        app.bundles[entry] = raw
