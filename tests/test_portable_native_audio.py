"""Opt-in CPU wheel acceptance with the release Python, no weights or user media."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1] / "modules/preprocessing/recording/runtime"


def test_confined_cpu_packages(tmp_path):
    release = os.getenv("EAR_TEST_NATIVE_CPU_RELEASE")
    if not release:
        pytest.skip("requires a disposable extracted release and networked package build")
    root = tmp_path / "runtime"
    root.mkdir()
    python = Path(release).resolve(strict=True) / "python/bin/python3.12"
    subprocess.run(
        [
            python,
            "-IBc",
            "import runpy, sys; from pathlib import Path; "
            "runpy.run_path('build_models.py')['install'](Path(sys.argv[1]), False)",
            root / "packages",
        ],
        cwd=RUNTIME,
        check=True,
    )
    shutil.copytree(
        python.parents[1], root / "python", ignore=shutil.ignore_patterns("site-packages")
    )
    (root / "isolated").mkdir()
    entry = root / "isolated/recognize"
    subprocess.run(["gcc", "-static", "-O2", RUNTIME / "isolate.c", "-o", entry], check=True)
    (root / "recognize.py").write_text(
        """import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / 'packages'))
import torch, torchaudio, transformers
assert torch.version.cuda is None
torch.backends.quantized.engine = 'qnnpack'
net = torch.nn.Sequential(torch.nn.Linear(16, 4)).eval()
model = torch.ao.quantization.quantize_dynamic(net, {torch.nn.Linear}, dtype=torch.qint8)
assert torch.isfinite(model(torch.ones(1, 16))).all()
x = torch.ones(1, 16000)
y = torchaudio.functional.resample(x, 16000, 8000)
assert y.shape == (1, 8000) and torch.isfinite(y).all()
"""
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    subprocess.run([entry, "--check", "cpu-cpu-cpu"], cwd=scratch, env={}, check=True, timeout=120)
