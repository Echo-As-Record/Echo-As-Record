"""运行已审阅的官方模板联调，复用模板自己的安装、预热和实例核验。"""

import argparse
import os
import subprocess
import sys
from pathlib import Path

from tests.integration.source import ROOT_DIR

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenon", type=Path, required=True)
    parser.add_argument("--trusted-template", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or os.geteuid() == 0:
        parser.error("请使用非 root 账号，不要禁用断言")
    template = args.trusted_template.resolve(strict=True)
    subprocess.run(
        [
            sys.executable,
            "-ISB",
            template / "tests/live.py",
            "--eupho",
            ROOT_DIR,
            "--tenon",
            args.tenon.resolve(strict=True),
        ],
        cwd=template,
        check=True,
    )
