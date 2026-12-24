"""声音处理器自己的布局、配置与完整性检查。只读受审文件，不执行包内程序。"""

import hashlib
import hmac
import json
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

if __package__:
    from .audio_decoder import Tools
    from .speech_contract import FIXTURE, MODEL, RESIDENT
    from .speech_peer import pin, unique
else:
    from audio_decoder import Tools
    from speech_contract import FIXTURE, MODEL, RESIDENT
    from speech_peer import pin, unique

STAMP = "ear-delivery.json"
SPEECH_FILES = (
    "tenon_speech.py",
    "speech_peer.py",
    "speech_contract.py",
    "delivery.py",
    "audio_layout.py",
    "audio_container.py",
    "audio_decoder.py",
    "audio_child.py",
)
_FILES = {
    *SPEECH_FILES,
    "tenon_sdk.py",
    "TENON-LICENSE",
    "package.toml",
    "run",
    "peer.json",
    "decoder.json",
}


@dataclass(frozen=True)
class Package:
    fingerprint: str
    name: str
    peer: dict[str, str]
    decoder: dict[str, str]
    proof: str | None = field(repr=False)

    def execution_proof(self) -> str:
        if not self.proof:
            raise ValueError("not staged")
        # package-v1：只发派生值，不把原始凭据或识别配置发给 Core。
        return hmac.digest(
            bytes.fromhex(self.proof),
            b"ear.package.v1\0" + bytes.fromhex(self.fingerprint),
            "sha256",
        ).hex()


def profile(peer: dict[str, str]) -> tuple[str, list[str]]:
    if peer["model"] not in (MODEL, FIXTURE):
        raise ValueError("invalid model")
    title = "语音转写（短录音）" if peer["model"] == MODEL else "测试替身（非识别）"
    if "mode" not in peer:
        return title, ["device_capture"]
    if peer["mode"] != RESIDENT:
        raise ValueError("invalid mode")
    return title + " · 同账号短时复用", ["scope", "device_capture"]


def _configuration(data: bytes) -> dict[str, str]:
    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict) or not all(
        isinstance(v, str) for v in cast(dict[str, object], value).values()
    ):
        raise ValueError("invalid speech configuration")
    return cast(dict[str, str], value)


def inspect_speech(root: Path, *, staged: bool = True) -> Package:
    """只读布局和受信入口的身份。配置与指纹使用同一次读取的字节。"""
    expected = _FILES | {STAMP} if staged else _FILES
    if (
        root.is_symlink()
        or not root.is_dir()
        or {p.name for p in root.iterdir()} != expected
    ):
        raise ValueError("unexpected audio package layout")
    digest = hashlib.sha256()
    config: dict[str, bytes] = {}
    for name in sorted(expected):
        path = root / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
            raise ValueError("invalid audio package entry")
        if name in (STAMP, "peer.json", "decoder.json", "package.toml"):
            if info.st_size > 128 * 1024:
                raise ValueError("invalid speech configuration")
            config[name] = path.read_bytes()
            if name == STAMP:
                continue
            content = hashlib.sha256(config[name]).digest()
        else:
            with path.open("rb") as f:
                content = hashlib.file_digest(f, "sha256").digest()
        digest.update(name.encode() + b"\0")
        digest.update(bytes([bool(info.st_mode & stat.S_IXUSR)]))
        digest.update(content)
    if not os.access(root / "run", os.X_OK):
        raise ValueError("missing executable")
    fingerprint = digest.hexdigest()
    proof = None
    if staged:
        stamp = _configuration(config[STAMP])
        if (
            set(stamp) != {"fingerprint", "proof"}
            or stamp["fingerprint"] != fingerprint
            or not re.fullmatch("[0-9a-f]{64}", stamp["proof"])
        ):
            raise ValueError("invalid speech delivery")
        proof = stamp["proof"]
    peer = _configuration(config["peer.json"])
    decoder = _configuration(config["decoder.json"])
    if set(peer) not in (
        {"path", "model", "sha256"},
        {"path", "model", "sha256", "mode"},
    ):
        raise ValueError("invalid speech peer")
    name, fields = profile(peer)
    doc = tomllib.loads(config["package.toml"].decode())
    (module,) = doc["modules"]
    spec = module["extensions"]["ear"]["processor"]
    if (
        doc["package"]["id"] != "speech"
        or doc["package"]["namespace"] != "demo"
        or module["id"] != "main"
        or doc["package"]["version"] != "0.3.0"
        or module["version"] != "0.3.0"
        or module["command"] != ["./run"]
        or module["name"] != name
        or spec["context_fields"] != fields
        or spec["proof_binding"] != "package-v1"
    ):
        raise ValueError("manifest and frozen profile disagree")
    if set(decoder) != {"ffmpeg", "ffprobe", "ffmpeg_path", "ffprobe_path"}:
        raise ValueError("invalid decoder configuration")
    if pin(Path(peer["path"]), peer["model"], resident="mode" in peer) != peer:
        raise ValueError("worker identity changed")
    if (
        Tools(Path(decoder["ffmpeg_path"]), Path(decoder["ffprobe_path"])).pin()
        != decoder
    ):
        raise ValueError("decoder identity changed")
    return Package(fingerprint, name, peer, decoder, proof)
