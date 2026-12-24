"""装配与登记使用的转写包检查；不在 Core 或处理器运行包中加载。"""

import json
import re
import stat
from pathlib import Path
from typing import cast

from .speech_contract import MODEL, proof_suffix
from .speech_peer import unique

SPEECH_FILES = (
    "tenon_rpc.py",
    "tenon_speech.py",
    "speech_peer.py",
    "speech_contract.py",
    "audio_layout.py",
    "audio_container.py",
    "audio_decoder.py",
    "audio_child.py",
)


def _configuration(path: Path) -> dict[str, str]:
    if path.stat().st_size > 128 * 1024:
        raise ValueError("invalid speech configuration")
    value = json.loads(path.read_bytes(), object_pairs_hook=unique)
    if not isinstance(value, dict) or not all(
        isinstance(v, str) for v in cast(dict[str, object], value).values()
    ):
        raise ValueError("invalid speech configuration")
    return cast(dict[str, str], value)


def inspect_speech(root: Path) -> str:
    """检查固定包布局与私有配置，登记时不执行或打开外部识别入口。"""
    expected = {
        *SPEECH_FILES,
        "tenon_sdk.py",
        "TENON-LICENSE",
        "ear-delivery.json",
        "package.toml",
        "run",
        "peer.json",
        "decoder.json",
    }
    if (
        root.is_symlink()
        or not root.is_dir()
        or {p.name for p in root.iterdir()} != expected
    ):
        raise ValueError("unexpected audio package layout")
    for name in expected:
        info = (root / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid audio package entry")
    peer = _configuration(root / "peer.json")
    if (
        set(peer)
        not in ({"path", "model", "sha256"}, {"path", "model", "sha256", "mode"})
        or not Path(peer["path"]).is_absolute()
        or not re.fullmatch("[a-f0-9]{64}", peer["sha256"])
    ):
        raise ValueError("invalid speech peer")
    mode = peer.get("mode")
    proof_suffix(peer["model"], mode, peer["sha256"] if mode is not None else None)
    decoder = _configuration(root / "decoder.json")
    if set(decoder) != {"ffmpeg", "ffprobe", "ffmpeg_path", "ffprobe_path"}:
        raise ValueError("invalid decoder configuration")
    for program in ("ffmpeg", "ffprobe"):
        path = Path(decoder[program + "_path"])
        if (
            not path.is_absolute()
            or path.name != program
            or not re.fullmatch("[a-f0-9]{64}", decoder[program])
        ):
            raise ValueError("invalid decoder identity")
    title = "语音转写（短录音）" if peer["model"] == MODEL else "测试替身（非识别）"
    return title + (" · 同账号短时复用" if mode is not None else "")
