"""Synthetic Core Audio timing, independent of the Linux fd transport."""

import io
import json
import struct
import sys
import time
from datetime import timedelta

import pytest
from ear_adapter import recognition_decode as decode


def _box(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I4s", len(data) + 8, tag) + data


def _movie(fault: str) -> bytes:
    # 18 AAC access units = 2112 priming + 16000 valid + 320 padding.
    tag = b" 00000000 00000840 00000140 0000000000003E80" + b" 00000000" * 8
    if fault == "padding":
        tag = tag.replace(b"00000140", b"00000141")
    if fault == "delay":
        tag = tag.replace(b"00000840", b"00000841")
    item = _box(
        b"----",
        _box(b"mean", bytes(4) + b"com.apple.iTunes")
        + _box(b"name", bytes(4) + b"iTunSMPB")
        + _box(b"data", struct.pack(">II", 1, 0) + tag),
    )
    if fault == "duplicate":
        item *= 2
    if fault == "truncated":
        item = item[:-1]
    meta = _box(b"meta", bytes(4) + _box(b"ilst", item))
    udta = _box(b"free" if fault == "misplaced" else b"udta", meta)
    return _box(b"ftyp", b"M4A " + bytes(4)) + _box(b"mdat", bytes(18)) + _box(b"moov", udta)


def _probe(fault: str) -> bytearray:
    stream = dict(
        codec_name="aac",
        profile="LC",
        codec_type="audio",
        channels=1,
        sample_rate="16000",
        time_base="1/16000",
        start_pts=2112,
        duration_ts=18432,
    )
    packets: list[dict[str, object]] = [
        dict(pts=i * 1024, duration=1024, pos=str(24 + i), size="1") for i in range(18)
    ]
    if fault != "missing-skip":
        packets[0]["side_data_list"] = [
            dict(
                side_data_type="Skip Samples",
                skip_samples=1024 if fault == "skip" else 2112,
                discard_padding=0,
            )
        ]
    if fault == "late":
        packets[0]["pts"] = 2112
    if fault == "gap":
        packets[1]["pos"] = "26"
    if fault == "alac":
        stream["codec_name"] = "alac"
    return bytearray(json.dumps(dict(streams=[stream], packets=packets)).encode())


def _track(fault: str):
    raw = _movie(fault)
    source = io.BytesIO(raw)
    span = timedelta(milliseconds=1002 if fault == "clock" else 1000)
    return decode._track(_probe(fault), source, decode._mp4(source, len(raw)), span)


def test_apple_aac_delay_already_removed_by_ffmpeg():
    track = _track("")
    assert track.frames == 16000
    assert track.full_frames == 16320


@pytest.mark.parametrize(
    "fault",
    [
        "delay",
        "padding",
        "duplicate",
        "truncated",
        "misplaced",
        "missing-skip",
        "skip",
        "late",
        "gap",
        "alac",
        "clock",
    ],
)
def test_reject_inconsistent_apple_timing(fault: str):
    with pytest.raises(ValueError):
        _track(fault)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux decoder transport")
def test_both_paths_trim_only_the_tail(monkeypatch: pytest.MonkeyPatch, tmp_path):
    raw = _movie("")
    samples = b"\x01\x02" * 16000
    pcm = samples + b"\x03\x04" * 320

    def run(command, source, cap, deadline, *, sink):
        source.seek(0)
        assert source.read() == raw
        if command[0] == "/trusted/ffprobe":
            reply = _probe("")
            return reply, len(reply)
        assert cap == len(pcm)
        if sink is None:
            return bytearray(pcm), len(pcm)
        return bytearray(), sink.write(pcm)

    monkeypatch.setattr(decode, "_run_to", run)
    decoder = decode.FFmpegDecoder("/trusted/ffmpeg", "/trusted/ffprobe")
    assert decoder._m4a(raw, timedelta(seconds=1))[44:] == samples
    output = io.BytesIO()
    assert decoder._long_pcm(
        io.BytesIO(raw),
        output,
        media_type="audio/mp4",
        size=len(raw),
        span=None,
        deadline=time.monotonic() + 10,
        scratch_dir=str(tmp_path),
    ) == (16000, "aac")
    assert output.getvalue() == samples
