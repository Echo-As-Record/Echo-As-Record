"""开发树联合装配的兼容入口。默认装配 Core，不加载任何功能模块。"""

import argparse
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.tenon_packages import build


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--speech",
        nargs=2,
        type=Path,
        metavar=("BIN", "PEER"),
        help="兼容入口：委派给受信开发树中的声音包工具",
    )
    parser.add_argument(
        "--speech-resident",
        action="store_true",
        help="仅与 --speech 同用，显式启用短驻留",
    )
    args = parser.parse_args()
    if args.speech_resident and not args.speech:
        parser.error("--speech-resident requires --speech BIN PEER")
    build(args.output)
    if not args.speech:
        return
    from src.ear_core.modules.installation import stage_processor

    # 只由操作者显式调用本仓库的构建工具。Core 的登记程序绝不加载被检查的程序。
    tool = Path(__file__).resolve().parent / "modules/speech/build_package.py"
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "source"
        subprocess.run(
            [
                sys.executable,
                "-EBs",
                tool,
                "build",
                source,
                *args.speech,
                *(["--resident"] if args.speech_resident else []),
            ],
            check=True,
        )
        stage_processor(source, args.output / "speech")


if __name__ == "__main__":
    main()
