"""Deterministically partition pytest's collected node IDs, then enforce that partition.

Weights v1: ``files`` maps repo-relative paths to total seconds, ``cases`` maps
exact node IDs to seconds, and ``split_files`` allows individual cases from
those files to move independently. ``default_case_seconds`` applies to unknown
cases when a file has no residual estimate; stale entries are harmless.

Unsplit files can have parameter labels that vary between pytest processes
(for example, temporary paths). Their file/function order and case counts must
match, and every currently collected case runs together. Files with split
cases require exact node IDs in both processes.
"""

from __future__ import annotations

import heapq
import json
import math
from collections import Counter
from collections.abc import Generator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

_VERSION = 1
_DEFAULT_CASE_SECONDS = 0.1


@dataclass(frozen=True)
class Weights:
    files: dict[str, float] = field(default_factory=dict)
    cases: dict[str, float] = field(default_factory=dict)
    split_files: frozenset[str] = frozenset()
    default_case_seconds: float = _DEFAULT_CASE_SECONDS


@dataclass(frozen=True)
class Plan:
    nodeids: tuple[str, ...]
    shards: tuple[tuple[str, ...], ...]
    split_files: frozenset[str]
    expected_seconds: tuple[float, ...] = ()


@dataclass(frozen=True)
class Options:
    path: Path
    shard: int | None = None
    shard_count: int | None = None
    weights: Weights = field(default_factory=Weights)


_OPTIONS = pytest.StashKey[Options]()
_COLLECTED = pytest.StashKey[tuple[str, ...]]()
_SELECTED = pytest.StashKey[tuple[str, ...]]()


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key {key!r}")
        value[key] = item
    return value


def _document(path: Path) -> dict[str, object]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if (
        not isinstance(document, dict)
        or type(document.get("version")) is not int
        or document["version"] != _VERSION
    ):
        raise ValueError(f"{path}: expected a version {_VERSION} JSON object")
    return document


def _seconds(value: object, where: str, *, positive: bool = False) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{where} must be a number of seconds")
    assert isinstance(value, (int, float))
    try:
        seconds = float(value)
    except OverflowError:
        seconds = math.inf
    if not math.isfinite(seconds) or seconds < 0 or (positive and seconds == 0):
        raise ValueError(f"{where} must be finite and {'positive' if positive else 'nonnegative'}")
    return seconds


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{where} must be an array of nonempty strings")
    result: tuple[str, ...] = tuple(value)
    seen: set[str] = set()
    for item in result:
        if item in seen:
            raise ValueError(f"{where} contains duplicate {item!r}")
        seen.add(item)
    return result


def _seconds_map(value: object, where: str) -> dict[str, float]:
    if not isinstance(value, dict) or not all(isinstance(key, str) and key for key in value):
        raise ValueError(f"{where} must map nonempty strings to seconds")
    return {key: _seconds(seconds, f"{where}[{key!r}]") for key, seconds in value.items()}


def read_weights(path: Path) -> Weights:
    document = _document(path)
    unknown = document.keys() - {"version", "files", "cases", "split_files", "default_case_seconds"}
    if unknown:
        raise ValueError(f"{path}: unknown weights fields: {', '.join(sorted(unknown))}")
    return Weights(
        files=_seconds_map(document.get("files", {}), "files"),
        cases=_seconds_map(document.get("cases", {}), "cases"),
        split_files=frozenset(_strings(document.get("split_files", []), "split_files")),
        default_case_seconds=_seconds(
            document.get("default_case_seconds", _DEFAULT_CASE_SECONDS),
            "default_case_seconds",
            positive=True,
        ),
    )


def _by_file(nodeids: Sequence[str]) -> dict[str, list[int]]:
    files: dict[str, list[int]] = {}
    for ordinal, nodeid in enumerate(nodeids):
        files.setdefault(nodeid.partition("::")[0], []).append(ordinal)
    return files


def _weighted_groups(nodeids: Sequence[str], weights: Weights) -> list[tuple[float, list[int]]]:
    groups: list[tuple[float, list[int]]] = []
    for path, ordinals in _by_file(nodeids).items():
        estimate = weights.files.get(path)
        exact = {i: weights.cases[nodeids[i]] for i in ordinals if nodeids[i] in weights.cases}
        observed = sum(exact.values())
        missing = len(ordinals) - len(exact)
        fallback = weights.default_case_seconds
        if missing and estimate is not None:
            if not exact or estimate > observed:
                fallback = (estimate - observed) / missing
            elif estimate > 0:
                # Measurements may be stale or the file may have gained cases.
                fallback = estimate / len(ordinals)
        if path in weights.split_files:
            groups.extend((exact.get(i, fallback), [i]) for i in ordinals)
        else:
            groups.append((observed + missing * fallback, ordinals))
    return groups


def make_plan(nodeids: Sequence[str], shard_count: int, weights: Weights | None = None) -> Plan:
    """Schedule the heaviest available groups first into the least-loaded shard."""
    if shard_count < 1:
        raise ValueError("shard count must be positive")
    nodeids = _strings(list(nodeids), "collection")
    weights = weights or Weights()
    groups = _weighted_groups(nodeids, weights)
    if len(groups) < shard_count:
        raise ValueError(
            f"cannot populate {shard_count} nonempty shards with {len(groups)} groups; "
            "reduce --ear-shards or allow more files to split"
        )
    ordinals: list[list[int]] = [[] for _ in range(shard_count)]
    loads = [(0.0, 0, shard) for shard in range(shard_count)]
    for seconds, group in sorted(groups, key=lambda pair: (-pair[0], pair[1][0])):
        load, size, index = heapq.heappop(loads)
        ordinals[index].extend(group)
        heapq.heappush(
            loads, (_seconds(load + seconds, "estimated shard load"), size + len(group), index)
        )
    expected = tuple(load for load, _, _ in sorted(loads, key=lambda shard: shard[2]))
    shards = tuple(tuple(nodeids[i] for i in sorted(indices)) for indices in ordinals)
    return Plan(nodeids, shards, weights.split_files.intersection(_by_file(nodeids)), expected)


def _write_plan(path: Path, plan: Plan) -> None:
    path.write_text(
        json.dumps(
            {
                "version": _VERSION,
                "nodeids": plan.nodeids,
                "shards": plan.shards,
                "split_files": sorted(plan.split_files),
                "expected_seconds": plan.expected_seconds,
            },
            indent=2,
            allow_nan=False,
        )
        + "\n",
        encoding="utf-8",
    )


def read_plan(path: Path) -> Plan:
    document = _document(path)
    nodeids = _strings(document.get("nodeids"), "plan nodeids")
    raw_shards = document.get("shards")
    if not isinstance(raw_shards, list) or not raw_shards:
        raise ValueError("plan must contain at least one shard")
    shards = tuple(_strings(shard, f"shard {i}") for i, shard in enumerate(raw_shards))
    positions = {nodeid: index for index, nodeid in enumerate(nodeids)}
    split_files = frozenset(_strings(document.get("split_files"), "plan split_files"))
    unknown_files = split_files.difference(_by_file(nodeids))
    if unknown_files:
        raise ValueError(f"plan declares unknown split file {min(unknown_files)!r}")
    seen: set[str] = set()
    assigned_files: dict[str, int] = {}
    for index, shard in enumerate(shards):
        if not shard:
            raise ValueError(f"shard {index} is empty")
        last = -1
        for nodeid in shard:
            if nodeid not in positions:
                raise ValueError(f"shard {index} contains unknown node ID {nodeid!r}")
            if nodeid in seen:
                raise ValueError(f"node ID {nodeid!r} is assigned to multiple shards")
            if positions[nodeid] <= last:
                raise ValueError(f"shard {index} changes original order at node ID {nodeid!r}")
            filename = nodeid.partition("::")[0]
            if filename not in split_files and assigned_files.setdefault(filename, index) != index:
                raise ValueError(f"unsplit file {filename!r} is assigned to multiple shards")
            seen.add(nodeid)
            last = positions[nodeid]
    if len(seen) != len(nodeids):
        missing = next(nodeid for nodeid in nodeids if nodeid not in seen)
        raise ValueError(f"shards omit {len(nodeids) - len(seen)} node IDs, including {missing!r}")
    estimates = document.get("expected_seconds")
    expected_seconds = ()
    if estimates is not None:
        if not isinstance(estimates, list) or len(estimates) != len(shards):
            raise ValueError("plan expected_seconds must contain one estimate per shard")
        expected_seconds = tuple(_seconds(value, "plan expected_seconds") for value in estimates)
    return Plan(nodeids, shards, split_files, expected_seconds)


def _signature(nodeids: tuple[str, ...], split_files: frozenset[str]) -> tuple[str, ...]:
    result = []
    for nodeid in nodeids:
        path, sep, case = nodeid.partition("::")
        if path in split_files:
            result.append(nodeid)
        else:
            result.append(path + sep + case.partition("[")[0])
    return tuple(result)


def _check_collection(expected: tuple[str, ...], actual: tuple[str, ...], context: str) -> None:
    if expected == actual:
        return
    before, after = Counter(expected), Counter(actual)
    missing, extra = before - after, after - before
    if missing or extra:
        samples = sorted(missing)[:2] + sorted(extra)[:2]
        detail = f"{missing.total()} missing, {extra.total()} unexpected; examples: {samples!r}"
    else:
        detail = "node ID order changed"
    raise pytest.UsageError(f"Ear shard: {context} mismatch ({detail})")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("Ear CI sharding")
    group.addoption("--ear-write-plan", type=Path, metavar="PATH", help="write a collection plan")
    group.addoption("--ear-shards", type=int, metavar="COUNT", help="number of shards (default 16)")
    group.addoption("--ear-weights", type=Path, metavar="PATH", help="read historical weights JSON")
    group.addoption("--ear-plan", type=Path, metavar="PATH", help="read an exact collection plan")
    group.addoption("--ear-shard", type=int, metavar="INDEX", help="select a 0-based shard")


def pytest_configure(config: pytest.Config) -> None:
    write = config.getoption("--ear-write-plan")
    read = config.getoption("--ear-plan")
    shard = config.getoption("--ear-shard")
    count = config.getoption("--ear-shards")
    weights_path = config.getoption("--ear-weights")
    if write is not None:
        if read is not None or shard is not None or not config.getoption("collectonly"):
            raise pytest.UsageError(
                "Ear shard: --ear-write-plan requires --collect-only and no worker options"
            )
        if count is not None and count < 1:
            raise pytest.UsageError("Ear shard: --ear-shards must be positive")
        try:
            weights = read_weights(weights_path) if weights_path is not None else Weights()
        except ValueError as exc:
            raise pytest.UsageError(f"Ear shard: {exc}") from exc
        config.stash[_OPTIONS] = Options(
            write, shard_count=16 if count is None else count, weights=weights
        )
    elif read is not None or shard is not None:
        if read is None or shard is None or shard < 0 or config.getoption("collectonly"):
            raise pytest.UsageError(
                "Ear shard: worker needs --ear-plan and valid --ear-shard without --collect-only"
            )
        if count is not None or weights_path is not None:
            raise pytest.UsageError(
                "Ear shard: --ear-shards and --ear-weights are planner options only"
            )
        config.stash[_OPTIONS] = Options(read, shard=shard)
    elif count is not None or weights_path is not None:
        raise pytest.UsageError(
            "Ear shard: --ear-shards and --ear-weights require --ear-write-plan"
        )


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> Generator[None, object, object]:
    if _OPTIONS not in config.stash:
        return (yield)
    options = config.stash[_OPTIONS]
    original = tuple(item.nodeid for item in items)
    result = yield
    _check_collection(original, tuple(item.nodeid for item in items), "collection hook")
    config.stash[_COLLECTED] = original
    if options.shard is not None:
        try:
            plan = read_plan(options.path)
            if options.shard >= len(plan.shards):
                raise ValueError(f"shard index {options.shard} outside 0..{len(plan.shards) - 1}")
            _strings(list(original), "collection")
        except ValueError as exc:
            raise pytest.UsageError(f"Ear shard: {exc}") from exc
        _check_collection(
            _signature(plan.nodeids, plan.split_files),
            _signature(original, plan.split_files),
            "full collection",
        )
        planned_ids = set(plan.shards[options.shard])
        expected = tuple(
            current
            for planned, current in zip(plan.nodeids, original, strict=True)
            if planned in planned_ids
        )
        selected_ids = set(expected)
        removed = [item for item in items if item.nodeid not in selected_ids]
        items[:] = [item for item in items if item.nodeid in selected_ids]
        config.stash[_SELECTED] = expected
        if removed:
            config.hook.pytest_deselected(items=removed)
    return result


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> None:
    if _OPTIONS not in session.config.stash or session.testsfailed:
        return
    options = session.config.stash[_OPTIONS]
    actual = tuple(item.nodeid for item in session.items)
    if options.shard_count is not None:
        _check_collection(session.config.stash[_COLLECTED], actual, "planner collection")
        try:
            plan = make_plan(actual, options.shard_count, options.weights)
            _write_plan(options.path, plan)
        except (ValueError, OSError) as exc:
            raise pytest.UsageError(f"Ear shard: {exc}") from exc
    else:
        _check_collection(session.config.stash[_SELECTED], actual, "worker selection")
