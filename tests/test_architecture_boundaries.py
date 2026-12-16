"""M0: compare concrete dependency identities, not the number of imports."""

import ast
import hashlib
import json
import tomllib
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from ear_api import earmod
from ear_api.application_policy import (
    ACTIVITY_APP,
    ACTIVITY_TOOL,
    OFFICIAL_APPLICATIONS,
    RELEASE_GRANTS,
)
from ear_api.module_manifests import discover_installed_modules, discover_internal_modules
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from tools.build_earmod import build

ROOT = Path(__file__).resolve().parents[1]
# These ship independently of the implementation, including in readers of old records.
PUBLIC = {
    "preprocessing/location/contracts",
    "preprocessing/recording/contracts",
    "preprocessing/recording/interface",
}

# Frozen exceptions, never runtime policy. Retire with the corresponding adapter.
IMPORTS = {
    # Client-facing status/errors, until the recording receipt port owns this projection.
    ("core/api/src/ear_api/client_support/upload_status.py", "ear_adapter.recording_intake"),
    ("core/api/src/ear_api/client_support/upload_status.py", "ear_adapter.bundled"),
    # Explicit operator CLI, not the inbox service.
    ("core/materials/src/ear_materials/builtin_dispatch.py", "ear_adapter.material_processing"),
    ("core/materials/src/ear_materials/builtin_dispatch.py", "geo_adapter.material_processing"),
    # Phone / legacy ingest bridge, until its recording handoff is a public interface.
    ("core/ingest/src/ear_ingest/octopus_bridge.py", "ear_adapter.native_channels"),
    *{
        (f"core/ingest/src/ear_ingest/{name}.py", "ear_adapter.recording_intake")
        for name in ("app", "earlink", "earlink_imports", "native", "octopus_finalized")
    },
}
# Keep release choices distinct from mandatory dependencies. In particular moving a
# wheel out of the stock extra and into core must not pass as an unchanged edge.
DEPENDENCIES = {
    ("core/ingest", "required", "ear-preprocess-recording"),
    ("core/api", "extra:recording", "ear-preprocess-recording"),
    *{
        ("core/api", "extra:stock", name)
        for name in (
            "ear-activity-notes",
            "ear-extraction",
            "ear-preprocess-recording",
            "ear-raw-materials",
            "ear-sequential-records",
        )
    },
}


def _project(path: Path):
    with (path / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)


def _owner(member: str) -> str | None:
    # A nested worker belongs to the same installation unit as its parent.
    if member.startswith("core/") or member in PUBLIC:
        return None
    return "/".join(member.split("/")[:2])


def _imports(path: Path):
    for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            yield node.module


def _workspace(root: Path):
    members = _project(root)["tool"]["uv"]["workspace"]["members"]
    projects = {}
    packages = {}
    for path in members:
        member = Path(path).relative_to("modules").as_posix()
        project = _project(root / path)["project"]
        name = canonicalize_name(project["name"])
        assert name not in projects, name
        projects[name] = member, project
        # One distribution may publish several import roots; do not guess from its name.
        for entry in (root / path / "src").iterdir():
            if entry.name.startswith((".", "__")):
                continue
            if entry.is_dir() or entry.suffix == ".py":
                assert entry.stem not in packages, entry
                packages[entry.stem] = member

    return projects, packages


def _edges(root: Path):
    projects, packages = _workspace(root)

    def crosses(source, target):
        return _owner(target) is not None and _owner(target) != _owner(source)

    imports, dependencies = set(), set()
    for member, project in projects.values():
        groups = [("required", project.get("dependencies", []))]
        groups.extend(
            (f"extra:{k}", v) for k, v in project.get("optional-dependencies", {}).items()
        )
        for group, requirements in groups:
            for spec in requirements:
                name = canonicalize_name(Requirement(spec).name)
                if name in projects and crosses(member, projects[name][0]):
                    dependencies.add((member, group, name))
        for path in (root / "modules" / member / "src").rglob("*.py"):
            for module in _imports(path):
                dest = packages.get(module.partition(".")[0])
                if dest and crosses(member, dest):
                    imports.add((path.relative_to(root / "modules").as_posix(), module))
    return imports, dependencies


def test_portable_does_not_import_business_implementations():
    # Portable's control plane lives outside the workspace. Acceptance scripts are clients.
    _, packages = _workspace(ROOT)
    business = {key for key, member in packages.items() if _owner(member) is not None}
    edges = {
        (path.relative_to(ROOT).as_posix(), module)
        for path in (ROOT / "deploy/portable").rglob("*.py")
        if not path.name.startswith(("test_", "accept_"))
        and "tests" not in path.relative_to(ROOT).parts
        for module in _imports(path)
        if module.partition(".")[0] in business
    }
    assert not edges


def test_no_new_business_implementation_dependencies():
    imports, dependencies = _edges(ROOT)
    # Equality also retires stale exemptions: a deleted edge cannot come back unnoticed.
    assert imports == IMPORTS
    assert dependencies == DEPENDENCIES


def test_edges_distinguish_same_count_swaps_and_dependency_scopes(tmp_path):
    members = ["core/host", "applications/a", "applications/b", "preprocessing/location/contracts"]
    (tmp_path / "pyproject.toml").write_text(
        f"[tool.uv.workspace]\nmembers = {['modules/' + m for m in members]!r}"
    )
    for folder, name in zip(members, ["host", "alpha", "beta", "contracts"], strict=True):
        member = tmp_path / "modules" / folder
        (member / "src" / name).mkdir(parents=True)
        (member / "pyproject.toml").write_text(f'[project]\nname = "{name}"')
    host = tmp_path / "modules/core/host"
    module = host / "src/host/example.py"
    module.write_text("from alpha import item\nimport contracts")
    (tmp_path / "modules/applications/a/src/alpha/task.py").write_text(
        "import alpha.local\nfrom . import local\ndef run():\n    import sys, beta.worker as w"
    )
    before, _ = _edges(tmp_path)
    assert before == {
        ("core/host/src/host/example.py", "alpha"),
        ("applications/a/src/alpha/task.py", "beta.worker"),
    }
    module.write_text("from beta.private import item")
    (host / "pyproject.toml").write_text(
        '[project]\nname="host"\ndependencies=["Alpha>=1"]\n'
        '[project.optional-dependencies]\nstock=["beta[worker]"]'
    )
    after, deps = _edges(tmp_path)
    assert after - before == {("core/host/src/host/example.py", "beta.private")}
    assert before - after == {("core/host/src/host/example.py", "alpha")}
    assert deps == {("core/host", "required", "alpha"), ("core/host", "extra:stock", "beta")}


def _providers(root: Path):
    projects, packages = _workspace(root)
    result = {}
    for member, project in projects.values():
        for key, target in project.get("entry-points", {}).get("ear.builtin.v1", {}).items():
            assert key not in result, f"duplicate provider: {key}"
            assert packages.get(target.partition(".")[0]) == member, (key, member, target)
            package = root / "modules" / member
            assert (package / "src" / Path(*target.split(".")).with_suffix(".py")).is_file(), target
            # Match the local manifest, not merely an ID present somewhere in the tree.
            paths = [
                p for p in (package / "manifest.json", package / "web/manifest.json") if p.is_file()
            ]
            assert len(paths) == 1, (key, paths)
            assert json.loads(paths[0].read_bytes())["metadata"]["id"] == key, (key, paths[0])
            result[key] = target
    return result


def test_workspace_providers_match_manifests_and_query_ceilings():
    declared = _providers(ROOT)
    # Inspect packaging metadata, never load code from a manifest.
    installed = entry_points(group="ear.builtin.v1")
    assert sorted((ep.name, ep.value) for ep in installed) == sorted(declared.items())
    web = discover_installed_modules()
    internal = discover_internal_modules()
    assert not web.keys() & internal.keys()
    assert set(declared) == set(RELEASE_GRANTS) | {
        "recording_upload",
        "device_exchange",
        ACTIVITY_TOOL,
    }
    assert set(declared) - set(web) == {"device_exchange", ACTIVITY_TOOL}
    assert {"device_exchange", ACTIVITY_TOOL} <= internal.keys()
    assert set(RELEASE_GRANTS) == OFFICIAL_APPLICATIONS | {"raw_materials"}
    for key, ceiling in RELEASE_GRANTS.items():
        manifest = web[key].manifest
        assert manifest.metadata.category == (
            "client_support" if key == "raw_materials" else "application"
        )
        assert manifest.bindings is not None
        requested = {s.name: s.version for s in manifest.bindings.requires}
        assert requested == ceiling, key
    assert {key for key, ceiling in RELEASE_GRANTS.items() if "query.receipts" in ceiling} == {
        "raw_materials"
    }


@pytest.mark.parametrize("key", sorted(OFFICIAL_APPLICATIONS))
def test_standalone_matches_workspace_including_child_worker(key):
    declared = _providers(ROOT)
    blob = build(key)
    package = earmod.load(blob, hashlib.sha256(blob).hexdigest())
    assert package.identifier == key and package.provider == declared[key]
    if key == ACTIVITY_APP:
        assert package.worker is not None
        assert package.worker.provider == declared[ACTIVITY_TOOL]
        assert package.worker.manifest == discover_internal_modules()[ACTIVITY_TOOL]
    else:
        assert package.worker is None
