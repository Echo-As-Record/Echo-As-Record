"""可在只有声音源码和锁定 SDK 的目录执行；所有工具均为合成替身。"""

import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

if __package__:
    from .build_package import build
    from .delivery import inspect_speech
else:
    from build_package import build
    from delivery import inspect_speech


class StandaloneTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        for name in ("ffmpeg", "ffprobe", "worker"):
            path = self.root / name
            path.write_text(
                "#!/bin/sh\necho 'Supported file protocols: Input: fd pipe Output: fd pipe'\n"
                if name != "worker"
                else "#!/bin/sh\nexit 77\n"
            )
            path.chmod(0o700)
        self.worker = self.root / "worker"
        self.package = self.root / "speech"

    def test_single_and_resident_are_distinct_and_unsigned(self) -> None:
        fingerprints: set[str] = set()
        for flag in (False, True):
            dest = self.root / str(flag)
            digest = build(dest, self.root, self.worker, fixture=True, resident=flag)
            checked = inspect_speech(dest, staged=False)
            self.assertIsNone(checked.proof)
            self.assertEqual(checked.fingerprint, digest)
            self.assertEqual("mode" in checked.peer, flag)
            self.assertEqual("同账号短时复用" in checked.name, flag)
            with self.assertRaises(ValueError):
                checked.execution_proof()
            self.assertFalse((dest / "ear-delivery.json").exists())
            self.assertFalse((dest / "tenon_rpc.py").exists())
            self.assertTrue((dest / "TENON-LICENSE").is_file())
            subprocess.run(
                [
                    sys.executable,
                    "-BES",
                    "-c",
                    "import tenon_speech;from pathlib import Path;import tenon_sdk;assert Path(tenon_sdk.__file__).parent==Path.cwd()",
                ],
                cwd=dest,
                check=True,
                timeout=10,
            )
            fingerprints.add(digest)
        self.assertEqual(len(fingerprints), 2)

    def test_mismatched_mode_or_model_is_rejected_without_execution(self) -> None:
        build(self.package, self.root, self.worker, fixture=True)
        path = self.package / "peer.json"
        original = json.loads(path.read_bytes())
        for change in (
            {"mode": "resident-v1"},
            {"mode": "unknown"},
            {"model": "unknown"},
            {"sha256": "0" * 64},
        ):
            path.write_text(json.dumps(original | change))
            with self.assertRaises(ValueError):
                inspect_speech(self.package, staged=False)
        path.write_text(json.dumps(original))
        for external in (self.worker, self.root / "ffmpeg", self.root / "ffprobe"):
            data = external.read_bytes()
            external.write_bytes(data + b"# changed\n")
            with self.assertRaises(ValueError):
                inspect_speech(self.package, staged=False)
            external.write_bytes(data)

    def test_staged_stamp_cannot_hide_replaced_code(self) -> None:
        digest = build(self.package, self.root, self.worker, fixture=True)
        stamp = self.package / "ear-delivery.json"
        stamp.write_text(json.dumps({"proof": "a" * 64, "fingerprint": digest}))
        checked = inspect_speech(self.package)
        code = self.package / "tenon_speech.py"
        code.write_bytes(code.read_bytes() + b"\n# changed\n")
        with self.assertRaises(ValueError):
            inspect_speech(self.package)
        self.assertNotIn("a" * 64, repr(checked))
