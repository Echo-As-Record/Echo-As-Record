"""Test image inputs against the locked workspace, not a historical package tree."""

import shlex
import tomllib
from itertools import pairwise
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ("Dockerfile", "Dockerfile.api", "Dockerfile.gateway", "Dockerfile.worker")


@pytest.mark.parametrize("name", IMAGES)
def test_docker_build_copies_locked_workspace_inputs_before_sync(name):
    dockerfile = (ROOT / "deploy" / name).read_text()
    before, marker, after = dockerfile.partition("RUN uv sync ")
    assert marker
    copied = set()
    for line in before.splitlines():
        if line.startswith("COPY ") and not line.startswith("COPY --from="):
            *sources, target = shlex.split(line)[1:]
            for src in sources:
                assert (ROOT / src).exists(), (name, src)
                assert target in ("./", src), "update test for remapped COPY paths"
                copied.add(Path(src))

    def check(path: Path):
        assert (ROOT / path).exists(), (name, path)
        assert any(path == src or src in path.parents for src in copied), (name, path)

    workspace = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"]
    for member in workspace["members"]:
        check(Path(member) / "pyproject.toml")
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    local = {p["name"]: p for p in lock["package"] if "editable" in p["source"]}
    args = shlex.split(after.splitlines()[0])
    pending = [v for k, v in pairwise(args) if k == "--package"]
    assert pending
    seen = set()
    while pending:
        pkg = pending.pop()
        if pkg in seen:
            continue
        seen.add(pkg)
        spec = local[pkg]
        path = Path(spec["source"]["editable"])
        check(path / "src")
        metadata = tomllib.loads((ROOT / path / "pyproject.toml").read_text())
        if readme := metadata["project"].get("readme"):
            check(path / readme)
        pending.extend(d["name"] for d in spec.get("dependencies", []) if d["name"] in local)
    if name == "Dockerfile.worker":
        assert {"ear-preprocess-recording", "ear-preprocess-location"} <= seen
        assert "ear-attribution" not in seen
    if "ear-api" in seen:
        check(Path("modules/core/api/hatch_build.py"))
        for manifest in (ROOT / "modules").glob("*/*/**/manifest.json"):
            if (
                manifest.relative_to(ROOT / "modules").parts[0]
                in {"applications", "collection", "preprocessing", "core", "extraction"}
                and "tests" not in manifest.parts
            ):
                check(manifest.relative_to(ROOT))
