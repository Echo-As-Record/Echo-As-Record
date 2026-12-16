"""Build a reviewed application and/or its independent release-side trust anchor offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import tomllib
from pathlib import Path

from ear_api import earmod
from ear_api.application_policy import (
    ACTIVITY_APP,
    ACTIVITY_NAMESPACE,
    ACTIVITY_TOOL,
    OFFICIAL_APPLICATIONS,
)
from ear_api.module_web_paths import regular_file

ROOT = Path(__file__).resolve().parents[1] / "modules/applications"


def _read(path: Path) -> bytes:
    if not regular_file(path) or path.stat().st_size > 1024 * 1024:
        raise ValueError("invalid application source")
    return path.read_bytes()


def _wheel(root: Path, identifier: str, ns: str) -> tuple[str, bytes]:
    """One flat, pure Python package; only dependencies already in the host ABI."""
    dependencies = {"ear-contracts", "ear-storage-client", "ear-module-sdk"}
    if identifier == ACTIVITY_TOOL:
        dependencies.update({"ear-llm-gateway", "httpx>=0.28"})
    project = tomllib.loads(_read(root / "pyproject.toml").decode())["project"]
    name, version = project["name"], project["version"]
    if (
        name != ns.replace("_", "-")
        or project["requires-python"] != ">=3.12"
        or set(project.get("dependencies", [])) - dependencies
    ):
        raise ValueError("unsupported package or dependency")
    provider = project["entry-points"]["ear.builtin.v1"][identifier]
    code = root / "src" / ns
    excluded = {"demo.py", "web_demo.py", "worker.py"} if identifier == ACTIVITY_TOOL else set()
    files = {f"{ns}/{p.name}": _read(p) for p in code.glob("*.py") if p.name not in excluded}
    meta = f"{ns}-{version}.dist-info"
    files[f"{meta}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: ear-modules 1\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    files[f"{meta}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        "Requires-Python: >=3.12\n"
        + "".join(f"Requires-Dist: {dep}\n" for dep in project.get("dependencies", []))
        + "\n"
    ).encode()
    files[f"{meta}/entry_points.txt"] = f"[ear.builtin.v1]\n{identifier} = {provider}\n".encode()
    record = f"{meta}/RECORD"
    files[record] = earmod.wheel_record(files, record)
    return f"{ns}-{version}-py3-none-any.whl", earmod.archive(files)


def build(identifier: str = "sequential_records") -> bytes:
    if identifier not in OFFICIAL_APPLICATIONS:
        raise ValueError("not an approved standalone application")
    root = ROOT / identifier
    wheel, blob = _wheel(root, identifier, "ear_" + identifier)
    web = root / "web"
    outer = {
        "manifest.json": _read(web / "manifest.json"),
        f"backend/{wheel}": blob,
    }
    if identifier == ACTIVITY_APP:
        worker = root / ACTIVITY_TOOL
        name, wheel_bytes = _wheel(worker, ACTIVITY_TOOL, ACTIVITY_NAMESPACE)
        outer["worker/manifest.json"] = _read(worker / "manifest.json")
        outer[f"worker/{name}"] = wheel_bytes
    for leaf in json.loads(outer["manifest.json"])["frontend"]["assets"]:
        if Path(leaf).name != leaf:
            raise ValueError("invalid asset name")
        outer[f"web/{leaf}"] = _read(web / leaf)
    outer["integrity.json"] = earmod.integrity(outer)
    result = earmod.archive(outer)
    if earmod.load(result, hashlib.sha256(result).hexdigest()).identifier != identifier:
        raise ValueError("application identity mismatch")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", action="append", choices=sorted(OFFICIAL_APPLICATIONS))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--output", type=Path)
    target.add_argument("--release-pins", type=Path)
    args = parser.parse_args()
    if args.release_pins:
        pins = {
            k: hashlib.sha256(build(k)).hexdigest()
            for k in sorted(args.module or OFFICIAL_APPLICATIONS)
        }
        with args.release_pins.open("x") as stream:
            json.dump(pins, stream, sort_keys=True)
    else:
        if args.module and len(args.module) != 1:
            parser.error("--output requires a single module")
        blob = build(args.module[0]) if args.module else build()
        with args.output.open("xb") as stream:
            stream.write(blob)
        print(hashlib.sha256(blob).hexdigest())


if __name__ == "__main__":
    main()
