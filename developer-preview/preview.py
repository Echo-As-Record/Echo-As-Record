"""Synthetic preview: demo, process, ui-check, ui-demo, check and loopback-only serve."""

import argparse
import json
import re
import secrets
import sys
import time
import tomllib
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import runtime
import uploader

ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"
DEFAULT = EXAMPLES / "conversation-processor"
SAMPLES = ("basic", "empty", "midnight", "part1", "part2", "tool", "unicode", "invalid", "other")
PROFILES = {
    "none": (),
    "records": ("records",),
    "metadata": ("metadata",),
    "content": ("content",),
    "full": ("records", "metadata", "content"),
}


def now():
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def fragment_id() -> str:
    """UUIDv7 for a fresh local trial, never a replacement ID on upload retries."""
    millis = time.time_ns() // 1_000_000
    bits = (millis << 80) | (7 << 76) | (secrets.randbits(12) << 64)
    return str(UUID(int=bits | (2 << 62) | secrets.randbits(62)))


def source(sample: str | bytes) -> tuple[dict, bytes]:
    """Stable IDs for fixtures; fresh IDs for explicitly piped synthetic inputs."""
    if isinstance(sample, bytes):
        if len(sample) > 64 * 1024:
            raise ValueError("fixture exceeds preview limit")
        meta = uploader.make_metadata(sample, fragment_id(), uploader.PREVIEW_DEVICE, "trial.json")
        return meta, sample
    index = SAMPLES.index(sample)
    path = ROOT / "fixtures" / "conversations" / (sample + ".json")
    payload = path.read_bytes()
    if len(payload) > 64 * 1024:
        raise ValueError("fixture exceeds preview limit")
    raw_id = uploader.SAMPLE_ID if not index else f"019b0000-0000-7000-8000-{index:012d}"
    meta = uploader.make_metadata(payload, raw_id, uploader.PREVIEW_DEVICE, path.name)
    return meta, payload


def timestamp(value):
    pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("expected RFC3339 UTC timestamp")
    return datetime.fromisoformat(value)


def validate(items, meta):
    if not isinstance(items, list) or len(items) > 100:
        raise ValueError("expected up to 100 results")
    left, right = (timestamp(meta[k]) for k in ("started_at", "ended_at"))
    evidence = ("observed", "computed", "inferred", "user_stated")
    for row in items:
        fields = {"type", "content", "evidence", "started_at", "ended_at"}
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("unexpected result fields")
        if not all(isinstance(row[k], str) and row[k].strip() for k in ("content", "type")):
            raise ValueError("missing result type or text")
        if len(row["content"].encode()) > 65536 or row["evidence"] not in evidence:
            raise ValueError("invalid content or evidence")
        start = timestamp(row["started_at"])
        if not left <= start < right:
            raise ValueError("preview result outside fragment")
        if row["ended_at"] is not None and not start < timestamp(row["ended_at"]) <= right:
            raise ValueError("invalid result end time")


class Lab:
    """Trusted test driver. Only fixed, synthetic users and in-memory state."""

    def __init__(self):
        self.raw = {}
        self.rows = {"alpha": [], "beta": []}
        self.done = {}

    def ingest(self, user, sample):
        if user not in self.rows:
            raise ValueError("unknown user")
        meta, payload = source(sample)
        key = user, meta["id"]
        if key in self.raw:
            if self.raw[key] != (meta, payload):
                raise ValueError("raw_data_conflict")
            return key[1]
        self.raw[key] = meta, payload
        self.rows[user].append(
            {
                "id": str(uuid4()),
                "type": "base",
                "raw_data_id": key[1],
                "content": "导入了一段合成 Agent 对话。",
                "evidence": "observed",
                "started_at": meta["started_at"],
                "ended_at": meta["ended_at"],
                "producer": "demo.core.main",
                "producer_version": "0.1.0",
                "batch_id": None,
                "updated_at": now(),
            }
        )
        return key[1]

    def process(self, user, raw_id, task_id, package=DEFAULT):
        meta, payload = self.raw[user, raw_id]
        spec = tomllib.loads((package / "package.toml").read_text("utf-8"))
        pkg = spec["package"]
        (module,) = spec["modules"]
        if module["extensions"]["ear"]["role"] != "processor":
            raise ValueError("expected processor")
        producer = f"{pkg['namespace']}.{pkg['id']}.{module['id']}"
        key = user, task_id
        target = raw_id, producer, module["version"]
        if key in self.done:
            original, result = self.done[key]
            if original != target:
                raise ValueError("task_conflict")
            return deepcopy(result)

        def read(method, args):
            if method != "read" or args != {"task_id": task_id}:
                raise ValueError("wrong task")
            return json.loads(payload)

        response = runtime.run_module(
            package, "demo.processor", "process", {"task_id": task_id}, {"demo.input": read}
        )
        if set(response) != {"items"}:
            raise ValueError("expected items only")
        items = response["items"]
        validate(items, meta)
        batch = str(uuid4())
        records = [
            dict(
                item,
                id=str(uuid4()),
                producer=producer,
                producer_version=module["version"],
                updated_at=now(),
                raw_data_id=raw_id,
                batch_id=batch,
            )
            for item in items
        ]
        result = {
            "status": "success" if records else "no_results",
            "batch_id": batch,
            "records": records,
        }
        self.rows[user].extend(records)
        self.done[key] = target, result
        return deepcopy(result)

    def inspect(self, user, raw_id, profile):
        if user not in self.rows or (user, raw_id) not in self.raw:
            raise ValueError("unknown target")

        def records(method, args):
            if method != "list" or args:
                raise ValueError("bad query")
            return {"items": self.rows[user]}

        def metadata(method, args):
            if method != "list" or args:
                raise ValueError("bad query")
            return {"items": [m for (owner, _), (m, _) in self.raw.items() if owner == user]}

        def content(method, args):
            if method != "read" or args != {"raw_data_id": raw_id}:
                raise ValueError("wrong input")
            return {"text": self.raw[user, raw_id][1].decode("utf8")}

        handlers = {"records": records, "metadata": metadata, "content": content}
        services = {"demo." + k: handlers[k] for k in PROFILES[profile]}
        return runtime.run_module(
            EXAMPLES / "minimal-app", "demo.reader", "inspect", {"raw_data_id": raw_id}, services
        )


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(required=True, dest="command")
    sub.add_parser("check", help="offline unittest suite")
    proc = sub.add_parser("process", help="run one trusted processor on a synthetic segment")
    proc.add_argument(
        "--package", type=Path, default=DEFAULT, help="trusted local package directory"
    )
    inputs = proc.add_mutually_exclusive_group()
    inputs.add_argument("--sample", choices=SAMPLES, default="basic")
    inputs.add_argument(
        "--synthetic-stdin",
        action="store_true",
        help="read one synthetic JSON fragment (64 KiB max), never upload",
    )
    demo = sub.add_parser("demo", help="processor → minimal app with selected grants")
    demo.add_argument("--user", choices=("alpha", "beta"), default="alpha")
    demo.add_argument("--profile", choices=PROFILES, default="records")
    validate = sub.add_parser("ui-check", help="check both static pages and export mappings")
    validate.add_argument("--root", type=Path, default=ROOT / "ui")
    sub.add_parser("ui-demo", help="exercise two apps with one offline editing client")
    http = sub.add_parser("serve", help="loopback-only UI mock, no real credentials")
    http.add_argument("--port", type=int, default=8092)
    args = cli.parse_args()
    if args.command == "ui-check":
        from ui.validate import validate_bundle

        validate_bundle(args.root)
        print("UI structure and export mappings OK (preview subset)")
        return 0
    if args.command == "ui-demo":
        from ui.bindings import demo
        from ui.gateway import Gateway

        output = demo(Gateway(), "alpha")
        sys.stdout.buffer.write(json.dumps(output, ensure_ascii=False, indent=2).encode() + b"\n")
        return 0
    if args.command == "serve":
        from ui.server import serve

        serve(args.port)
        return 0
    if args.command == "check":
        tests = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
        if not tests.countTestCases():
            raise ValueError("missing preview tests")
        return 0 if unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful() else 1
    lab = Lab()
    if args.command == "process":
        sample = sys.stdin.buffer.read(65537) if args.synthetic_stdin else args.sample
        raw_id = lab.ingest("alpha", sample)
        result = lab.process("alpha", raw_id, "task-1", args.package.resolve())
    else:
        raw_id = lab.ingest(args.user, "basic" if args.user == "alpha" else "other")
        status = lab.process(args.user, raw_id, "task-1")["status"]
        result = {
            "preview_user": args.user,
            "profile": args.profile,
            "task": status,
            "app": lab.inspect(args.user, raw_id, args.profile),
        }
    # Piped output must stay UTF-8 even when the system locale isn't UTF-8.
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False, indent=2).encode() + b"\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (runtime.PreviewError, OSError, KeyError, TypeError, ValueError) as exc:
        print("Preview failed:", exc, file=sys.stderr)
        sys.exit(1)
