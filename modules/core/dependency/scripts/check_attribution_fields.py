"""Report when origin/dev registers each attribution relation and ships its owner.

`--no-fetch` inspects the local remote-tracking ref. Neither mode writes project files.
Exit 0 when both domains have matching registration and source, 1 if pending, 2 on error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REMOTE = "origin"
DEV = f"{REMOTE}/dev"
REGISTRY = "contracts/registry/data-types.json"
DOMAINS = {
    "person": (
        "recording_attribution",
        "modules/preprocessing/recording/src/ear_recording_attribution",
    ),
    "place": (
        "location_attribution",
        "modules/preprocessing/location/src/ear_location_attribution",
    ),
}


class GitError(RuntimeError):
    pass


def git(*args: str, cwd: Path, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if check and proc.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout if proc.returncode == 0 else ""


def ref_exists(ref: str, cwd: Path) -> bool:
    return bool(git("rev-parse", "--verify", "--quiet", ref, cwd=cwd, check=False).strip())


def show(ref: str, path: str, cwd: Path) -> str | None:
    if not ref_exists(ref, cwd):
        return None
    out = subprocess.run(
        ["git", "show", f"{ref}:{path}"], cwd=cwd, capture_output=True, text=True, encoding="utf-8"
    )
    return out.stdout if out.returncode == 0 else None


def check(cwd: Path) -> dict:
    registry = show(DEV, REGISTRY, cwd)
    if registry is None:
        raise GitError(f"{DEV}:{REGISTRY} 读不到")
    registered = json.loads(registry)["data_types"]
    signals = {}
    for kind, (owner, directory) in DOMAINS.items():
        relation = f"{kind}_attribution"
        source_id = git(
            "rev-parse", "--verify", f"{DEV}:{directory}/payloads.py", cwd=cwd, check=False
        ).strip()
        spec = registered.get(relation, {})
        if (
            source_id
            and registered.get(kind, {}).get("writer") == owner
            and spec.get("writer") == owner
            and spec.get("time_from") == "subject_id"
        ):
            signals[relation] = {"owner": owner, "source": source_id}
    digest = hashlib.sha256(json.dumps(signals, sort_keys=True).encode()).hexdigest()
    return {
        "ready": len(signals) == len(DOMAINS),
        "signals": signals,
        "fingerprint": digest[:16] if signals else None,
        "heads": {DEV: git("rev-parse", "--short", DEV, cwd=cwd).strip()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="检查录音与位置写者是否分别登记归属类型")
    parser.add_argument("--no-fetch", action="store_true", help="不执行 git fetch")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()
    cwd = Path(__file__).resolve().parent
    try:
        if not args.no_fetch:
            git("fetch", "--quiet", REMOTE, cwd=cwd)
        result = check(cwd)
    except (GitError, json.JSONDecodeError) as exc:
        print(f"检查失败：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    elif result["ready"]:
        print("人物与地点归属写者均已登记：")
        for name, detail in result["signals"].items():
            print(f"  - {name}: {detail}")
    else:
        heads = ", ".join(f"{k}={v}" for k, v in result["heads"].items())
        print(f"尚未找到完整的分域归属登记（{heads}）")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
