"""Pinned worker with MOSS on CUDA and ECAPA/PaNNs strictly on CPU.

Based on the vm-octopus GPU rollout adapter. No rollout metrics, network,
credentials, or CLI-configured Python dependencies. Keep the validated legacy
worker unchanged; this is an isolated one-shot process, not a model daemon.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any


def main() -> int:
    # Under python -I -B, neither the script directory nor caller PYTHONPATH
    # participates. Pin the worker directory and the trusted, read-only deps.
    sys.path.extend((str(Path(__file__).resolve().parent), "/assets/pydeps"))
    import ear_legacy_recognition_worker as legacy

    providers = legacy.LegacyProviders

    class SplitProviders(providers):
        def __init__(self, audio: legacy.Input, assets: legacy.Assets, root: Path) -> None:
            import importlib
            import os
            from dataclasses import replace

            if assets.device == "cpu":
                # No CUDA initialization or implicit device selection for CPU jobs.
                super().__init__(audio, replace(assets, moss_cpu_fp32=True, cpu_threads=2), root)
                return
            if assets.device != "cuda":
                raise legacy.Rejected
            # legacy._offline has already scrubbed the environment.
            os.environ.update(
                OMP_NUM_THREADS="2",
                MKL_NUM_THREADS="2",
                OPENBLAS_NUM_THREADS="1",
                NUMBA_NUM_THREADS="1",
                TOKENIZERS_PARALLELISM="false",
                TORCHINDUCTOR_CACHE_DIR=str(root / "inductor"),
                NUMBA_CACHE_DIR=str(root / "numba"),
                MPLCONFIGDIR=str(root / "matplotlib"),
            )
            torch = importlib.import_module("torch")
            if torch.__version__ != "2.5.1+cu124" or not torch.cuda.is_available():
                raise legacy.Rejected
            torch.set_num_threads(2)
            torch.set_num_interop_threads(1)
            torch.cuda.set_per_process_memory_fraction(0.62, 0)

            # Let the original worker check and initialize the pinned providers
            # in the CPU profile, then replace *only* the still-unloaded MOSS.
            super().__init__(audio, replace(assets, device="cpu"), root)
            moss = importlib.import_module("ear.providers.speech_moss")

            class CudaMoss(moss.MossSpeechUnderstandingModule):
                def _load(self) -> tuple[Any, Any, Any, str]:
                    bundle = super()._load()
                    if (
                        bundle[2].type != "cuda"
                        or next(bundle[0].parameters()).device.type != "cuda"
                    ):
                        raise legacy.Rejected
                    return bundle

            self._moss = CudaMoss(
                self,
                model_id=str(assets.moss),
                device="cuda",
                inference_window_ms=legacy.MAX_MS,
                inference_timeout=legacy.TIMEOUT,
                local_files_only=True,
            )

    legacy.LegacyProviders = SplitProviders
    return legacy.main()


if __name__ == "__main__":
    raise SystemExit(main())
