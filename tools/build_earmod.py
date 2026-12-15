"""Build a reviewed application and/or its independent release-side trust anchor offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import tomllib
from pathlib import Path

from ear_api import earmod
from ear_api.application_policy import OFFICIAL_APPLICATIONS
from ear_api.module_web_paths import regular_file

ROOT = Path(__file__).resolve().parents[1] / "modules/applications"


def _read(path: Path) -> bytes:
    if not regular_file(path) or path.stat().st_size > 1024 * 1024:
        raise ValueError("invalid application source")
    return path.read_bytes()


def build(identifier: str = "sequential_records") -> bytes:
    """One flat, pure Python package; only dependencies already in the host ABI."""
    if identifier not in OFFICIAL_APPLICATIONS:
        raise ValueError("not an approved standalone application")
    root = ROOT / identifier
    project = tomllib.loads(_read(root / "pyproject.toml").decode())["project"]
    name, version = project["name"], project["version"]
    ns = "ear_" + identifier
    if (
        name != ns.replace("_", "-")
        or project["requires-python"] != ">=3.12"
        or set(project["dependencies"]) - {"ear-contracts", "ear-storage-client", "ear-module-sdk"}
    ):
        raise ValueError("unsupported package or dependency")
    provider = project["entry-points"]["ear.builtin.v1"][identifier]
    code = root / "src" / ns
    files = {f"{ns}/{p.name}": _read(p) for p in code.glob("*.py")}
    meta = f"{ns}-{version}.dist-info"
    files[f"{meta}/WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: ear-modules 1\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    files[f"{meta}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        "Requires-Python: >=3.12\n"
        + "".join(f"Requires-Dist: {dep}\n" for dep in project["dependencies"])
        + "\n"
    ).encode()
    files[f"{meta}/entry_points.txt"] = f"[ear.builtin.v1]\n{identifier} = {provider}\n".encode()
    record = f"{meta}/RECORD"
    files[record] = earmod.wheel_record(files, record)
    web = root / "web"
    outer = {
        "manifest.json": _read(web / "manifest.json"),
        f"backend/{ns}-{version}-py3-none-any.whl": earmod.archive(files),
    }
    for leaf in json.loads(outer["manifest.json"])["frontend"]["assets"]:
        if Path(leaf).name != leaf:
            raise ValueError("invalid asset name")
        outer[f"web/{leaf}"] = _read(web / leaf)
    outer["integrity.json"] = earmod.integrity(outer)
    result = earmod.archive(outer)
    earmod.load(result, hashlib.sha256(result).hexdigest())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module", default="sequential_records")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--output", type=Path)
    target.add_argument("--release-pins", type=Path)
    args = parser.parse_args()
    if args.release_pins:
        pins = {k: hashlib.sha256(build(k)).hexdigest() for k in sorted(OFFICIAL_APPLICATIONS)}
        with args.release_pins.open("x") as stream:
            json.dump(pins, stream, sort_keys=True)
    else:
        blob = build(args.module)
        with args.output.open("xb") as stream:
            stream.write(blob)
        print(hashlib.sha256(blob).hexdigest())


if __name__ == "__main__":
    main()
