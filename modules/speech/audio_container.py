"""解码前校验受限容器。MOV 逻辑改编自同仓 26563fb 的
modules/preprocessing/recording/src/ear_adapter/recognition_decode.py。
只支持普通单音轨 AAC-LC 和 PCM16 WAV，不接受播放列表或引用其他文件。
"""

import json
import re
import struct
from dataclasses import dataclass
from typing import IO, Any

if __package__:
    from .audio_layout import MAX_SECONDS, RATE
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_layout import MAX_SECONDS, RATE

_AAC_FRAME = 1024
_APPLE_DELAY = 2112


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("invalid audio structure")


def mp4_boxes(
    source: IO[bytes], file_size: int
) -> tuple[tuple[int, int], tuple[int, int]]:
    # Every byte of the single mdat must be accounted for by visible packets,
    # even when a MOV edit list would otherwise hide packets.
    left = 0
    seen: set[bytes] = set()
    extent = moov = (0, 0)
    for _ in range(32):
        if left == file_size:
            break
        _require(file_size - left >= 8)
        source.seek(left)
        box = source.read(8)
        _require(len(box) == 8)
        size, tag = struct.unpack(">I4s", box)
        _require(left != 0 or tag == b"ftyp")
        _require(tag in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide"))
        head = 8
        if size == 1:
            _require(file_size - left >= 16)
            extended = source.read(8)
            _require(len(extended) == 8)
            size = struct.unpack(">Q", extended)[0]
            head = 16
        elif size == 0 and tag == b"mdat":
            size = file_size - left
        _require(head <= size <= file_size - left)
        if tag in (b"ftyp", b"moov", b"mdat"):
            _require(tag not in seen and size >= head + (8 if tag == b"ftyp" else 1))
            seen.add(tag)
        if tag == b"moov":
            moov = (left + head, left + size)
        if tag == b"mdat":
            extent = (left + head, left + size)
        left += size
    _require(left == file_size and len(seen) == 3)
    return extent, moov


def _child(source: IO[bytes], bounds: tuple[int, int], name: bytes) -> tuple[int, int]:
    """Find one direct child in the ordinary (32-bit size) Apple metadata layout."""
    pos, end = bounds
    found = None
    for _ in range(64):
        if pos == end:
            break
        _require(end - pos >= 8)
        source.seek(pos)
        header = source.read(8)
        _require(len(header) == 8)
        size, tag = struct.unpack(">I4s", header)
        _require(8 <= size <= end - pos)
        if tag == name:
            _require(found is None)
            found = pos + 8, pos + size
        pos += size
    if pos != end or found is None:
        raise ValueError
    return found


def _apple_frames(source: IO[bytes], moov: tuple[int, int], declared: int) -> int:
    """Verify the iPhone gapless tag against the full encoded sample count."""
    udta = _child(source, moov, b"udta")
    start, end = _child(source, udta, b"meta")
    source.seek(start)
    _require(end - start >= 4 and source.read(4) == bytes(4))
    items = _child(source, (start + 4, end), b"ilst")
    start, end = _child(source, items, b"----")
    # Only the standard iTunes freeform item, including its type and locale.
    _require(end - start == 180)
    source.seek(start)
    item = source.read(180)
    prefix = (
        struct.pack(">I4sI", 28, b"mean", 0)
        + b"com.apple.iTunes"
        + struct.pack(">I4sI", 20, b"name", 0)
        + b"iTunSMPB"
        + struct.pack(">I4sII", 132, b"data", 1, 0)
    )
    _require(len(item) == 180 and item.startswith(prefix))
    fields = item[len(prefix) :]
    _require(
        re.fullmatch(
            rb" 00000000 [0-9A-Fa-f]{8} [0-9A-Fa-f]{8} [0-9A-Fa-f]{16}( 00000000){8}",
            fields,
        )
        is not None
    )
    delay, padding, frames = (int(field, 16) for field in fields.split()[1:4])
    _require(
        delay == _APPLE_DELAY
        and padding < _AAC_FRAME
        and delay + frames + padding == declared
    )
    return frames


def _number(text: object) -> int:
    if (
        not isinstance(text, str)
        or not 0 < len(text) <= 9
        or not text.isascii()
        or not text.isdecimal()
    ):
        raise ValueError
    return int(text)


def _ceil_frames(samples: int, rate: int) -> int:
    return (samples * RATE + rate - 1) // rate


@dataclass(frozen=True, slots=True)
class Track:
    codec: str
    frames: int  # presentation span rounded up to the output sample grid
    full_frames: int  # same, if the decoder emits the whole final AAC access unit


def aac_track(
    reply: bytearray,
    source: IO[bytes],
    boxes: tuple[tuple[int, int], tuple[int, int]],
) -> Track:
    extent, moov = boxes
    info: dict[str, Any] = json.loads(reply)
    streams, packets = info["streams"], info["packets"]
    _require(len(streams) == 1 and type(packets) is list and 0 < len(packets) <= 90_000)
    s = streams[0]
    codec = s["codec_name"]
    _require(
        s["codec_type"] == "audio"
        and (codec == "aac" and s.get("profile") == "LC")
        and type(s["channels"]) is int
        and s["channels"] in (1, 2)
        and type(s["start_pts"]) is int
        and s["start_pts"] in (0, _APPLE_DELAY)
    )
    rate = _number(s["sample_rate"])
    _require(16_000 <= rate <= 48_000 and s["time_base"] == f"1/{rate}")
    declared = s["duration_ts"]
    apple = s["start_pts"] == _APPLE_DELAY
    if apple:
        _require(codec == "aac" and rate == RATE and s["channels"] == 1)
        _require(type(declared) is int and declared % _AAC_FRAME == 0)
        frames = _apple_frames(source, moov, declared)
        _require(rate <= frames <= MAX_SECONDS * rate)
    else:
        _require(type(declared) is int and rate <= declared <= MAX_SECONDS * rate)
        frames = _ceil_frames(declared, rate)

    cursor, limit = extent
    clock = tail = 0
    for i, packet in enumerate(packets):
        pos, size = _number(packet["pos"]), _number(packet["size"])
        _require(pos == cursor and 0 < size <= limit - cursor)
        cursor += size
        pts, n = packet["pts"], packet["duration"]
        _require(type(pts) is int and type(n) is int and n > 0)
        side_data = packet.get("side_data_list")
        if i == 0 and apple:
            # FFmpeg already skips the encoder delay. Count this packet in
            # the encoded timeline and trim only the verified tail below.
            _require(
                side_data
                == [
                    {
                        "side_data_type": "Skip Samples",
                        "skip_samples": _APPLE_DELAY,
                        "discard_padding": 0,
                    }
                ]
            )
        elif i == 0 and codec == "aac" and pts == -_AAC_FRAME:
            # Permit only one explicitly signalled priming frame, skipped by FFmpeg.
            _require(
                n == _AAC_FRAME
                and side_data
                == [
                    {
                        "side_data_type": "Skip Samples",
                        "skip_samples": _AAC_FRAME,
                        "discard_padding": 0,
                    }
                ]
            )
            continue
        elif side_data:
            raise ValueError
        _require(pts == clock)
        if codec == "aac":
            _require(n == _AAC_FRAME or (i == len(packets) - 1 and n < _AAC_FRAME))
            tail = _AAC_FRAME - n
        clock += n
        _require(clock <= declared)
    _require(cursor == limit and clock == declared)
    if apple:
        return Track(codec, frames, declared - _APPLE_DELAY)
    # Only a short final AAC-LC packet can justify trim. Its duration, not the
    # manifest clock, identifies at most 1023 padding samples at source rate.
    # Never synthesize samples or trim an unexplained discrepancy.
    return Track(codec, frames, _ceil_frames(declared + tail, rate))


def wav_track(source: IO[bytes], size: int) -> Track:
    source.seek(0)
    riff, total, wave = struct.unpack("<4sI4s", source.read(12))
    _require((riff, wave, total) == (b"RIFF", b"WAVE", size - 8))
    rate = block = length = 0
    cursor = 12
    for _ in range(128):
        if cursor == size:
            break
        source.seek(cursor)
        tag, n = struct.unpack("<4sI", source.read(8))
        cursor += 8 + n + n % 2
        _require(cursor <= size)
        if tag == b"fmt ":
            _require(not rate and n in (16, 18))
            kind, channels, rate, bps, block, bits = struct.unpack(
                "<HHIIHH", source.read(16)
            )
            _require(kind == 1 and channels in (1, 2) and 16000 <= rate <= 48000)
            _require(bits == 16 and block == 2 * channels and bps == block * rate)
            if n == 18:
                _require(source.read(2) == bytes(2))
        elif tag == b"data":
            _require(not length and block > 0 and n > 0 and n % block == 0)
            length = n
        else:
            _require(tag in (b"LIST", b"JUNK", b"fact", b"bext"))
    _require(cursor == size and block > 0 and length > 0 and size - length <= 65536)
    _require(rate <= length // block <= MAX_SECONDS * rate)
    frames = _ceil_frames(length // block, rate)
    _require(RATE <= frames <= MAX_SECONDS * RATE)
    return Track("pcm_s16le", frames, frames)
