"""在新的输出目录装配本地源码包；不读取实例配置，也不安装或启动服务。"""

import argparse
import importlib.metadata
import json
import secrets
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULES = ROOT / "modules"
RPC = ROOT / "src/tenon_rpc.py"
# 仅复制运行时白名单。Core 仍依赖转写契约和采样时钟，不交付解码器、模型或其他模块的入口。
CORE_FILES = (
    "contracts/ui/call.schema.json",
    "contracts/ui/page.schema.json",
    "modules/__init__.py",
    "modules/speech/__init__.py",
    "modules/conversation/package.toml",
    "modules/speech/package.toml",
    "modules/speech/audio_layout.py",
    "modules/speech/speech_contract.py",
    "src/__init__.py",
    "src/ear_core/__init__.py",
    "src/ear_core/__main__.py",
    "src/ear_core/auth.py",
    "src/ear_core/common.py",
    "src/ear_core/config.py",
    "src/ear_core/database.py",
    "src/ear_core/event_query.py",
    "src/ear_core/gateway/__init__.py",
    "src/ear_core/gateway/calls.py",
    "src/ear_core/gateway/ui.py",
    "src/ear_core/http/__init__.py",
    "src/ear_core/http/errors.py",
    "src/ear_core/http/limits.py",
    "src/ear_core/modules/__init__.py",
    "src/ear_core/modules/api.py",
    "src/ear_core/modules/catalog.py",
    "src/ear_core/modules/models.py",
    "src/ear_core/processing/__init__.py",
    "src/ear_core/processing/api.py",
    "src/ear_core/processing/context.py",
    "src/ear_core/processing/declarations.py",
    "src/ear_core/processing/grants.py",
    "src/ear_core/processing/registry.py",
    "src/ear_core/processing/stream.py",
    "src/ear_core/processing/tasks.py",
    "src/ear_core/processing/worker.py",
    "src/ear_core/raw_data/__init__.py",
    "src/ear_core/raw_data/api.py",
    "src/ear_core/raw_data/models.py",
    "src/ear_core/raw_data/query.py",
    "src/ear_core/raw_data/storage.py",
    "src/ear_core/records/__init__.py",
    "src/ear_core/records/api.py",
    "src/ear_core/records/base.py",
    "src/ear_core/records/formats.py",
    "src/ear_core/records/models.py",
    "src/ear_core/records/storage.py",
    "src/ear_core/server.py",
    "src/ear_core/sql/apps.sql",
    "src/ear_core/sql/processing.sql",
    "src/ear_core/sql/records.sql",
    "src/ear_core/sql/schema.sql",
    "src/ear_core/tenon.py",
    "src/tenon_rpc.py",
)


def _copy_files(source: Path, target: Path, files: tuple[str, ...]) -> None:
    for name in files:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, dest)


def _bundle_sdk(target: Path) -> None:
    # 从当前受锁定的安装包提取实现和许可证；不扫描 site-packages，也不依赖运行时联网。
    dist = importlib.metadata.distribution("tenon-module-sdk")
    files = dist.files or []
    (source,) = [f for f in files if str(f) == "tenon_sdk/__init__.py"]
    (license_file,) = [
        f for f in files if str(f).endswith(".dist-info/licenses/LICENSE")
    ]
    shutil.copyfile(source.locate(), target / "tenon_sdk.py")
    shutil.copyfile(license_file.locate(), target / "TENON-LICENSE")


def _runner(target: Path, entry: str, *, core: bool = False) -> None:
    _bundle_sdk(target)
    # 不 resolve venv 解释器；只有 Core 需要 site-packages。
    flags = "-B -E -s -u" if core else "-B -E -S -u"
    runner = target / "run"
    runner.write_text(
        f'#!/bin/sh\ncd -- "${{0%/*}}" || exit 1\nexec {shlex.quote(sys.executable)} {flags} {entry}\n',
        encoding="utf-8",
    )
    runner.chmod(0o700)


def build(output: Path) -> None:
    output.mkdir(mode=0o700)
    core = output / "core"
    core.mkdir(mode=0o700)
    _copy_files(ROOT, core, CORE_FILES)
    shutil.copyfile(ROOT / "package.toml", core / "package.toml")
    _runner(core, "-m src.ear_core.tenon", core=True)

    conversation = output / "conversation"
    conversation.mkdir(mode=0o700)
    _copy_files(
        MODULES / "conversation",
        conversation,
        ("package.toml", "conversation_processor.py", "tenon_conversation.py"),
    )
    shutil.copyfile(RPC, conversation / "tenon_rpc.py")
    _runner(conversation, "./tenon_conversation.py")


def build_speech(
    target: Path,
    bin_dir: Path,
    peer: Path,
    *,
    fixture: bool = False,
    resident: bool = False,
) -> None:
    from modules.speech.audio_decoder import Tools
    from modules.speech.speech_contract import FIXTURE, MODEL
    from modules.speech.speech_peer import pin
    from src.ear_core.modules.installation import SPEECH_FILES, STAMP, fingerprint

    worker = pin(peer, FIXTURE if fixture else MODEL, resident=resident)
    tools = Tools(bin_dir / "ffmpeg", bin_dir / "ffprobe")
    pins = tools.pin()
    tools.verify(pins)
    target.mkdir(mode=0o700)
    (target / "decoder.json").write_text(json.dumps(pins), encoding="utf-8")
    (target / "peer.json").write_text(json.dumps(worker), encoding="utf-8")
    for file in SPEECH_FILES:
        source = RPC if file == "tenon_rpc.py" else MODULES / "speech" / file
        shutil.copyfile(source, target / file)
    shutil.copyfile(MODULES / "speech/package.toml", target / "package.toml")
    _runner(target, "./tenon_speech.py")
    stamp = {"proof": secrets.token_hex(32), "fingerprint": fingerprint(target)}
    (target / STAMP).write_text(json.dumps(stamp), encoding="utf-8")
    (target / STAMP).chmod(0o600)


def build_daily(target: Path) -> None:
    """只装配日报应用；保留 E 版的模块身份、服务和私有文档目录。"""
    from tempfile import TemporaryDirectory

    from src.ear_core.modules.installation import stage

    with TemporaryDirectory() as tmp:
        src = Path(tmp)
        _copy_files(MODULES / "daily_report", src, ("package.toml", "report.page.json"))
        _copy_files(
            ROOT,
            src,
            (
                "src/__init__.py",
                "src/tenon_rpc.py",
                "modules/__init__.py",
                "modules/daily_report/__init__.py",
                "modules/daily_report/dated_documents.py",
                "modules/daily_report/service.py",
                "modules/daily_report/selection.py",
                "modules/daily_report/store.py",
            ),
        )
        _runner(src, "-m modules.daily_report.service")
        stage(src, target)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="装配 Core、对话处理器及可选模块", allow_abbrev=False
    )
    parser.add_argument("output", type=Path)
    parser.add_argument("--daily", action="store_true", help="同时装配个人日报")
    parser.add_argument(
        "--daily-only", action="store_true", help="只输出一份日报交付包"
    )
    parser.add_argument(
        "--speech",
        nargs=2,
        type=Path,
        metavar=("BIN", "PEER"),
        help="装配独立语音转写；使用可信受限解码目录和单次本机识别入口",
    )
    parser.add_argument(
        "--speech-resident",
        action="store_true",
        help="仅与 --speech 同用；需要支持 resident-v1 的独立可信入口",
    )
    args = parser.parse_args()
    if args.speech_resident and not args.speech:
        parser.error("--speech-resident requires --speech BIN PEER")
    if args.daily_only:
        if args.daily or args.speech:
            parser.error("--daily-only 与 --daily、--speech 互斥")
        build_daily(args.output)
    else:
        build(args.output)
    if args.daily:
        build_daily(args.output / "report")
    if args.speech:
        build_speech(
            args.output / "speech",
            args.speech[0],
            args.speech[1],
            resident=args.speech_resident,
        )


if __name__ == "__main__":
    main()
