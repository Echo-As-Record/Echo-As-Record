"""Build-time composition for stock releases. Never applied to an instance or user settings."""

import hashlib
import json
import sys
from pathlib import Path


def compose(bundle: Path) -> None:
    path = bundle / "module-grants.json"
    profile = json.loads(path.read_bytes())
    if profile.get("version") != 2 or set(profile["modules"]) != {"recording_upload"}:
        raise ValueError("expected the recording-only build manifest")
    inventory = bundle / "runtimes/recording_upload/inventory.json"
    with inventory.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != profile["modules"]["recording_upload"]["options"]["sha256"]:
        raise ValueError("unbound stock recording profile")
    profile["modules"]["activity"] = {
        "accept_new": True,
        "services": {"storage.transcript_extraction": 1, "model.generate": 1},
        "options": {"recording_profile": "local-" + digest},
    }
    path.write_text(json.dumps(profile, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    compose(Path(sys.argv[1]))
