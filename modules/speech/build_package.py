"""从独立声音模块源码生成私有待审目录，或检查一份既有成品。不读取 Ear 实例。"""

import argparse
import importlib.metadata
import json
import shlex
import shutil
import sys
from pathlib import Path

if __package__:
    from .audio_decoder import Tools
    from .delivery import SPEECH_FILES, inspect_speech, profile
    from .speech_contract import FIXTURE, MODEL
    from .speech_peer import pin
else:
    from audio_decoder import Tools
    from delivery import SPEECH_FILES, inspect_speech, profile
    from speech_contract import FIXTURE, MODEL
    from speech_peer import pin

ROOT = Path(__file__).resolve().parent


def build(
    target: Path,
    bin_dir: Path,
    peer: Path,
    *,
    fixture: bool = False,
    resident: bool = False,
) -> str:
    worker = pin(peer, FIXTURE if fixture else MODEL, resident=resident)
    tools = Tools(bin_dir / "ffmpeg", bin_dir / "ffprobe")
    pins = tools.pin()
    tools.verify(pins)
    name, fields = profile(worker)
    manifest = (ROOT / "package.toml").read_text(encoding="utf-8")
    manifest = manifest.replace(
        'name = "语音转写（短录音）"', f"name = {json.dumps(name, ensure_ascii=False)}"
    ).replace(
        'context_fields = ["device_capture"]', f"context_fields = {json.dumps(fields)}"
    )
    sdk = importlib.metadata.distribution("tenon-module-sdk")
    files = sdk.files or []
    (code,) = [f for f in files if str(f) == "tenon_sdk/__init__.py"]
    (license_file,) = [
        f for f in files if str(f).endswith(".dist-info/licenses/LICENSE")
    ]
    target.mkdir(mode=0o700)
    for file in SPEECH_FILES:
        shutil.copyfile(ROOT / file, target / file)
    shutil.copyfile(code.locate(), target / "tenon_sdk.py")
    shutil.copyfile(license_file.locate(), target / "TENON-LICENSE")
    (target / "package.toml").write_text(manifest, encoding="utf-8")
    (target / "decoder.json").write_text(json.dumps(pins), encoding="utf-8")
    (target / "peer.json").write_text(json.dumps(worker), encoding="utf-8")
    runner = target / "run"
    runner.write_text(
        f'#!/bin/sh\ncd -- "${{0%/*}}" || exit 1\nexec {shlex.quote(sys.executable)} -B -E -S -u ./tenon_speech.py\n'
    )
    runner.chmod(0o700)
    return inspect_speech(target, staged=False).fingerprint


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    pack = sub.add_parser("build", allow_abbrev=False)
    pack.add_argument("output", type=Path)
    pack.add_argument("decoder", type=Path)
    pack.add_argument("peer", type=Path)
    pack.add_argument("--resident", action="store_true")
    pack.add_argument(
        "--fixture", action="store_true", help="明确标记为合成测试替身，非真实识别"
    )
    check = sub.add_parser("check", allow_abbrev=False)
    check.add_argument("package", type=Path)
    check.add_argument(
        "--staged", action="store_true", help="已由管理员暂存并签发私有证明"
    )
    args = parser.parse_args()
    if args.cmd == "build":
        print(
            build(
                args.output,
                args.decoder,
                args.peer,
                fixture=args.fixture,
                resident=args.resident,
            )
        )
    else:
        result = inspect_speech(args.package, staged=args.staged)
        print(result.name, file=sys.stderr)
        print(result.fingerprint)


if __name__ == "__main__":
    main()
