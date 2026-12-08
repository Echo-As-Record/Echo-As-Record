"""Synthetic bytes only: never load a model, invoke Docker or touch a GPU."""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import recording_profile as r

DECODE = "sha256:" + ("a" * 64)
RECOGNIZE = "sha256:" + ("b" * 64)


@pytest.fixture
def bundle(tmp_path):
    root = tmp_path / "offline"
    root.mkdir()
    for role in r.DIRS:
        directory = root / role
        directory.mkdir()
        (directory / "pinned").write_bytes(b"fake artifact")
    for role, snapshot in [("ecapa", r.ECAPA), ("moss", r.MOSS)]:
        p = root / role / "snapshots" / snapshot
        p.mkdir(parents=True)
        (p / "model.bin").symlink_to("../../pinned")
    for role in r.FILES:
        (root / role).write_bytes(b"fixture only")
    return root


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "missing",
        "wrong-image",
        "wrong-role",
        "wrong-user",
        "mode",
        "unknown",
        "duplicate",
        "basis",
    ],
)
def test_reviewed_recording_checks_local_oci_roles(bundle, bad, monkeypatch):
    if os.geteuid() == 0:
        monkeypatch.setattr(r.os, "geteuid", lambda: 1000)
    receipt = r.profile(bundle, DECODE, RECOGNIZE)
    p = bundle.parent / "contract"
    d = dict(
        assets=str(bundle),
        decode_image=DECODE,
        recognize_image=RECOGNIZE,
        expected_basis_sha256=receipt["basis_sha256"],
    )
    if bad == "unknown":
        d["arbitrary"] = "no"
    if bad == "basis":
        d["expected_basis_sha256"] = "0" * 64
    text = json.dumps(d)
    if bad == "duplicate":
        text = text[:-1] + ',"assets":"duplicate"}'
    p.write_text(text)
    p.chmod(0o644 if bad == "mode" else 0o600)
    seen = []

    def docker(*args):
        assert (
            args[:3] == ("image", "inspect", "--format")
            and args[-1] in {DECODE, RECOGNIZE}
            and len(args) == 5
        )
        seen.append(args[-1])
        role = "decode" if args[-1] == DECODE else "recognize"
        if bad == "missing":
            raise ValueError("no cached image")
        values = [
            args[-1] if bad != "wrong-image" else DECODE,
            "linux",
            "amd64",
            "1000:1000" if bad == "wrong-user" else "0:0",
            [
                "/usr/local/bin/python3",
                "-I",
                "-S",
                "-B",
                "/opt/ear-offline/ear_recording_offline.py",
                "server",
            ],
            ["decode" if bad == "wrong-role" else role],
        ]
        return "\n".join(map(json.dumps, values))

    if bad is None:
        result = r.reviewed_recording(p, docker)
        assert set(result) == {"adapter_version", "launcher_argv", "ffmpeg_path", "ffprobe_path"}
        assert result["adapter_version"] == receipt["adapter_version"] and seen == [
            DECODE,
            RECOGNIZE,
        ]
    else:
        with pytest.raises(ValueError):
            r.reviewed_recording(p, docker)


def test_content_bound_profile_and_no_launch(bundle, monkeypatch):
    if os.geteuid() == 0:
        monkeypatch.setattr(r.os, "geteuid", lambda: 1000)
    result = r.profile(bundle, DECODE, RECOGNIZE)
    from ear_recording_contracts.native_audio import NATIVE_ADAPTER_VERSION, NATIVE_PROFILE

    assert NATIVE_PROFILE.fullmatch(result["model_profile"])
    assert result["adapter_version"] == NATIVE_ADAPTER_VERSION + "+" + result["model_profile"]
    assert (
        not result["dispatch_authorized"]
        and not result["live_proof"]
        and not result["reviewed_digest_matched"]
    )
    assert r.profile(bundle, DECODE, RECOGNIZE, result["basis_sha256"])["reviewed_digest_matched"]
    assert result["decode_args"] == ["decode", "--peer-uid", "10001"]
    assert result["recognize_args"] == [
        "recognize",
        "--model-profile",
        result["model_profile"],
        "--peer-uid",
        "10001",
    ]
    assert len(result["basis"]["assets"]) == 8
    (bundle / "moss/pinned").write_bytes(b"changed model")
    with pytest.raises(ValueError):
        r.profile(bundle, DECODE, RECOGNIZE, result["basis_sha256"])


@pytest.mark.parametrize(
    "bad", ["symlink", "writable", "extra", "snapshot", "fifo", "image", "hardlink"]
)
def test_reject_unreviewable_inputs(bundle, bad, monkeypatch):
    if os.geteuid() == 0:
        monkeypatch.setattr(r.os, "geteuid", lambda: 1000)
    if bad == "symlink":
        (bundle / "moss/other").symlink_to("../../nope")
    if bad == "writable":
        (bundle / "source/pinned").chmod(0o666)
    if bad == "extra":
        (bundle / "credentials").write_bytes(b"never inspect")
    if bad == "snapshot":
        (bundle / "moss/snapshots" / r.MOSS).rename(bundle / "moss/snapshots/unreviewed")
    if bad == "fifo":
        os.mkfifo(bundle / "source/pipe")
    if bad == "hardlink":
        os.link(bundle / "source/pinned", bundle / "source/other")
    with pytest.raises((ValueError, OSError)):
        r.profile(bundle, "example:latest" if bad == "image" else DECODE, RECOGNIZE)
