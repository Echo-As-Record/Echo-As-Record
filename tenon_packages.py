"""在新的输出目录装配本地源码包；不读取实例配置，也不安装或启动服务。"""

import argparse
import json
import secrets
import shlex
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CORE_FILES = (
    "app_api.py",
    "app_catalog.py",
    "app_models.py",
    "app_ui.py",
    "app_gateway.py",
    "auth.py",
    "audio_layout.py",
    "speech_contract.py",
    "common.py",
    "config.py",
    "database.py",
    "errors.py",
    "event_query.py",
    "main.py",
    "processing.py",
    "processing_api.py",
    "processing_stream.py",
    "processing_worker.py",
    "raw_api.py",
    "raw_models.py",
    "raw_query.py",
    "raw_storage.py",
    "record_api.py",
    "record_base.py",
    "record_format.py",
    "record_models.py",
    "record_storage.py",
    "request_limits.py",
    "tenon_core.py",
    "tenon_rpc.py",
)
PROCESSOR_FILES = ("conversation_processor.py", "tenon_conversation.py", "tenon_rpc.py")


def build(output: Path) -> None:
    output.mkdir(mode=0o700)
    for name, files, entry in (
        ("core", CORE_FILES, "tenon_core.py"),
        ("conversation", PROCESSOR_FILES, "tenon_conversation.py"),
    ):
        target = output / name
        target.mkdir(mode=0o700)
        for filename in files:
            shutil.copyfile(ROOT / filename, target / filename)
        if name == "core":
            (target / "app_schemas").mkdir()
            for schema in ("page.schema.json", "call.schema.json"):
                shutil.copyfile(
                    ROOT / "app_schemas" / schema, target / "app_schemas" / schema
                )
        shutil.copyfile(ROOT / "tenon" / name / "package.toml", target / "package.toml")
        # 本地开发包绑定构建时的解释器。不能 resolve venv 中的 python 符号链接。
        python = shlex.quote(sys.executable)
        runner = target / "run"
        flags = "-B -E -s -u" if name == "core" else "-B -E -S -u"
        runner.write_text(
            f"#!/bin/sh\nexec {python} {flags} ./{entry}\n", encoding="utf-8"
        )
        runner.chmod(0o700)


def build_audio(target: Path) -> None:
    """装配一次交付；包含私有证明，不能公开。"""
    _build_stream(target, None)


def build_segments(target: Path, bin_dir: Path) -> None:
    _build_stream(target, bin_dir)


def build_speech(
    target: Path,
    bin_dir: Path,
    peer: Path,
    *,
    fixture: bool = False,
    resident: bool = False,
) -> None:
    from speech_contract import FIXTURE, MODEL
    from speech_peer import pin

    _build_stream(
        target, bin_dir, pin(peer, FIXTURE if fixture else MODEL, resident=resident)
    )


def _build_stream(
    target: Path, bin_dir: Path | None, peer: dict[str, str] | None = None
) -> None:
    from app_deploy import STAMP, fingerprint

    name = "segments" if bin_dir is not None else "audio"
    files = ["tenon_audio.py", "tenon_rpc.py"]
    target.mkdir(mode=0o700)
    if bin_dir is not None:
        from audio_decoder import Tools

        tools = Tools(bin_dir / "ffmpeg", bin_dir / "ffprobe")
        pins = tools.pin()
        tools.verify(pins)
        (target / "decoder.json").write_text(json.dumps(pins), encoding="utf-8")
        files.extend(
            [
                "audio_child.py",
                "audio_decoder.py",
                "audio_layout.py",
                "audio_container.py",
                "tenon_segments.py",
            ]
        )
    if peer is not None:
        name = "speech"
        files.extend(["tenon_speech.py", "speech_peer.py", "speech_contract.py"])
        (target / "peer.json").write_text(json.dumps(peer), encoding="utf-8")
    for file in files:
        shutil.copyfile(ROOT / file, target / file)
    shutil.copyfile(ROOT / "tenon" / name / "package.toml", target / "package.toml")
    runner = target / "run"
    runner.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -E -S -u ./tenon_{name}.py\n",
        encoding="utf-8",
    )
    runner.chmod(0o700)
    stamp = {"proof": secrets.token_hex(32), "fingerprint": fingerprint(target)}
    (target / STAMP).write_text(json.dumps(stamp), encoding="utf-8")
    (target / STAMP).chmod(0o600)


def build_daily(target: Path) -> None:
    """只装配日报应用；保留 E 版的模块身份、服务和私有文档目录。"""
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmp:
        src = Path(tmp)
        package = ROOT / "apps" / "daily_report"
        for asset in ("package.toml", "report.page.json"):
            shutil.copyfile(package / asset, src / asset)
        code = src / "apps" / "daily_report"
        code.mkdir(parents=True)
        for filename in ("service.py", "selection.py", "store.py"):
            shutil.copyfile(package / filename, code / filename)
        _stage_app(src, target, "-m apps.daily_report.service")


def _stage_app(src: Path, target: Path, entry: str) -> None:
    from app_deploy import stage

    for common in ("tenon_rpc.py", "dated_documents.py"):
        shutil.copyfile(ROOT / common, src / common)
    runner = src / "run"
    runner.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -B -E -S -u {entry}\n",
        encoding="utf-8",
    )
    runner.chmod(0o700)
    stage(src, target)


def build_examples(output: Path) -> None:
    from tempfile import TemporaryDirectory

    build_daily(output / "report")
    with TemporaryDirectory() as tmp:
        src = Path(tmp)
        for filename in ("package.toml", "rehearsal.page.json"):
            shutil.copyfile(ROOT / "examples" / "rehearsal" / filename, src / filename)
        shutil.copyfile(ROOT / "examples" / "dated_app.py", src / "dated_app.py")
        _stage_app(src, output / "rehearsal", "./dated_app.py")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成两个 Tenon 本机开发包")
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--examples", action="store_true", help="同时装配两个演示应用，仅供合成数据联调"
    )
    parser.add_argument(
        "--daily-only", action="store_true", help="只输出一份日报交付包"
    )
    parser.add_argument(
        "--audio", action="store_true", help="额外装配独立音频校验模块，不做语音识别"
    )
    parser.add_argument(
        "--segments",
        type=Path,
        metavar="BIN",
        help="使用受信的受限 FFmpeg 绝对目录装配独立分段模块",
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
        if args.examples or args.audio or args.segments or args.speech:
            parser.error(
                "--daily-only 与 --examples、--audio、--segments、--speech 互斥"
            )
        build_daily(args.output)
    else:
        build(args.output)
    if args.examples:
        build_examples(args.output)
    if args.audio:
        build_audio(args.output / "audio")
    if args.segments:
        build_segments(args.output / "segments", args.segments)
    if args.speech:
        build_speech(
            args.output / "speech",
            args.speech[0],
            args.speech[1],
            resident=args.speech_resident,
        )
