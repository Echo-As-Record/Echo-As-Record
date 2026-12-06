"""Test the CI partition, including actual pytest collection and execution."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

import pytest

from tools.ci_pytest_shard import Weights, make_plan, read_plan, read_weights

_ROOT = Path(__file__).resolve().parents[1]


def _json(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_plan_balances_files_and_cases_without_losing_new_ids() -> None:
    a, b, c, d, e = (
        "a.py::test_x",
        "a.py::test_x_new",
        "b.py::test_heavy",
        "b.py::test_new",
        "c.py::test_new",
    )
    nodeids = (a, c, b, d, e)  # Relative order need not be file-sorted.
    weights = Weights(
        files={"a.py": 12, "b.py": 12, "gone.py": 1000},
        cases={c: 11, "b.py::test_gone": 1000},
        split_files=frozenset({"b.py", "gone.py"}),
        default_case_seconds=2,
    )
    plan = make_plan(nodeids, 2, weights)
    assert plan == make_plan(nodeids, 2, weights)
    assert plan.shards == ((a, b, d), (c, e))
    assert plan.expected_seconds == (13, 13)
    assert plan.split_files == frozenset({"b.py"})
    assert Counter(n for shard in plan.shards for n in shard) == Counter(nodeids)


def test_zero_weight_groups_still_populate_all_shards() -> None:
    assert make_plan(
        ("a.py::test_a", "b.py::test_b"), 2, Weights(files={"a.py": 0, "b.py": 0})
    ).shards == (("a.py::test_a",), ("b.py::test_b",))


@pytest.mark.parametrize(
    ("nodeids", "shards", "error"),
    [
        (("a.py::test_x", "a.py::test_x"), 1, "duplicate"),
        (("a.py::test_x", "a.py::test_y"), 2, "nonempty"),
        ((), 1, "nonempty"),
        (("a.py::test_x",), 0, "must be positive"),
    ],
)
def test_impossible_partition_fails(nodeids: tuple[str, ...], shards: int, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        make_plan(nodeids, shards)


@pytest.mark.parametrize(
    ("shards", "split_files", "error"),
    [
        ([[], ["a.py::x", "a.py::y"]], [], "is empty"),
        ([["a.py::x", "a.py::x"]], [], "duplicate"),
        ([["a.py::x", "a.py::y"], ["a.py::x"]], ["a.py"], "multiple shards"),
        ([["a.py::x"]], [], "omit"),
        ([["a.py::x", "a.py::z"]], [], "unknown node ID"),
        ([["a.py::y", "a.py::x"]], [], "original order"),
        ([["a.py::x"], ["a.py::y"]], [], "unsplit file"),
        ([["a.py::x", "a.py::y"]], ["z.py"], "unknown split file"),
    ],
)
def test_manifest_rejects_malformed_partitions(
    tmp_path: Path, shards: list[list[str]], split_files: list[str], error: str
) -> None:
    path = tmp_path / "plan.json"
    _json(
        path,
        {
            "version": 1,
            "nodeids": ["a.py::x", "a.py::y"],
            "shards": shards,
            "split_files": split_files,
        },
    )
    with pytest.raises(ValueError, match=error):
        read_plan(path)


@pytest.mark.parametrize(
    "raw",
    [
        '{"version":true}',
        '{"version":1,"version":1}',
        '{"version":1,"files":{"a.py":NaN}}',
        '{"version":1,"cases":{"a.py::x":-1}}',
        '{"version":1,"split_files":["a.py","a.py"]}',
        '{"version":1,"default_case_seconds":0}',
    ],
)
def test_rejects_invalid_weights(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "weights.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError):
        read_weights(path)


def _pytest(
    cwd: Path, *args: str, seed: str = "planner", extra: str = ""
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    env.update(
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONPATH=str(_ROOT),
        PARAM_SEED=seed,
        EXTRA_TEST_CASE=extra,
    )
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tools.ci_pytest_shard", "-q", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_dynamic.py").write_text(
        """\
import os
from pathlib import Path
import pytest

N = 3 if os.environ['EXTRA_TEST_CASE'] else 2

ids = [os.environ['PARAM_SEED'] + '[::' + str(n) for n in range(N)]

@pytest.mark.parametrize('n', range(N), ids=ids)
def test_dynamic(n, request):
    with Path('executed.txt').open('a') as log:
        print(request.node.nodeid, file=log)
""",
        encoding="utf-8",
    )
    (tmp_path / "test_stable.py").write_text(
        """\
from pathlib import Path
import pytest

@pytest.mark.parametrize('n', [1, pytest.param(2, marks=pytest.mark.skip(reason='intentional')), 3])
def test_stable(n, request):
    with Path('executed.txt').open('a') as log:
        print(request.node.nodeid, file=log)
""",
        encoding="utf-8",
    )
    return tmp_path


def _collect(suite: Path, split_file: str = "test_stable.py") -> dict:
    _json(suite / "weights.json", {"version": 1, "split_files": [split_file]})
    outcome = _pytest(
        suite,
        "--collect-only",
        "--ear-write-plan=plan.json",
        "--ear-shards=2",
        "--ear-weights=weights.json",
    )
    assert outcome.returncode == 0, outcome.stdout + outcome.stderr
    assert not (suite / "executed.txt").exists()
    return json.loads((suite / "plan.json").read_text(encoding="utf-8"))


def test_cli_runs_exact_relative_order_and_preserves_skips(suite: Path) -> None:
    manifest = _collect(suite)
    all_seen: list[str] = []
    for i, expected in enumerate(manifest["shards"]):
        executed = suite / "executed.txt"
        result = _pytest(
            suite,
            "--ear-plan=plan.json",
            f"--ear-shard={i}",
            "--junitxml=report.xml",
            seed="worker",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert ElementTree.parse(suite / "report.xml").findall(".//testcase")
        ids = [nodeid.replace("[planner[::", "[worker[::") for nodeid in expected]
        skipped = [nodeid for nodeid in ids if nodeid == "test_stable.py::test_stable[2]"]
        assert len(ElementTree.parse(suite / "report.xml").findall(".//skipped")) == len(skipped)
        observed = executed.read_text(encoding="utf-8").splitlines() if executed.exists() else []
        assert observed == [nodeid for nodeid in ids if nodeid not in skipped]
        all_seen.extend(ids)
        executed.unlink(missing_ok=True)
    assert Counter(all_seen) == Counter(
        nodeid.replace("[planner[::", "[worker[::") for nodeid in manifest["nodeids"]
    )


@pytest.mark.parametrize(
    ("split_file", "extra", "error"),
    [("test_stable.py", "1", "1 unexpected"), ("test_dynamic.py", "", "full collection mismatch")],
)
def test_cli_detects_collection_drift_before_any_case_runs(
    suite: Path, split_file: str, extra: str, error: str
) -> None:
    _collect(suite, split_file)
    outcome = _pytest(suite, "--ear-plan=plan.json", "--ear-shard=0", seed="worker", extra=extra)
    assert outcome.returncode == pytest.ExitCode.USAGE_ERROR, outcome.stdout + outcome.stderr
    assert error in outcome.stderr
    assert not (suite / "executed.txt").exists()


def test_cli_rejects_index_filtering_and_collect_only_workers(suite: Path) -> None:
    _collect(suite)
    for arguments, message in [
        (("--ear-shard=2",), "outside 0..1"),
        (("--ear-shard=0", "-k", "stable"), "collection hook mismatch"),
        (("--ear-shard=0", "--collect-only"), "without --collect-only"),
    ]:
        outcome = _pytest(suite, "--ear-plan=plan.json", *arguments)
        assert outcome.returncode == pytest.ExitCode.USAGE_ERROR, outcome.stdout + outcome.stderr
        assert message in outcome.stderr
    assert not (suite / "executed.txt").exists()
