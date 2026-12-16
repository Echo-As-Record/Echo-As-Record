"""One scoped pass on the ordinary Linux portable EAR instance, under the service UID."""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.config import Binding
from ear_api.private_settings import PrivateSettingsFile
from ear_device_exchange.materials import bind_material_source
from psycopg.conninfo import make_conninfo


def read(path, limit=65536):
    file = PrivateSettingsFile(path, limit, "unavailable", trusted_parents=True)
    with file.locked(write=False) as fd:
        return json.loads(file.read(fd) or b"{}")


def watch(args):
    """Recheck the live module, account and private files in a fresh process per pass."""
    state = args.checkpoint_dir
    if not state.is_dir() or state.stat().st_uid != os.geteuid() or state.stat().st_mode & 0o077:
        raise PermissionError("private progress directory required")
    lock = os.open(state / "monitor.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    status = PrivateSettingsFile(state / "monitor.json", 4096, "status", trusted_parents=True)
    argv = [x for x in sys.argv[1:] if x != "--watch"]
    while not (state / "pause").exists():
        result = subprocess.run(
            [sys.executable, "-B", "-m", "tools.desktop_dialogue_portable", *argv],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        try:
            reply = json.loads(result.stdout)
        except ValueError:
            reply = {"error": "worker_unavailable"}
        summary = {k: v for k, v in reply.items() if type(v) in (int, bool)}
        summary.update(
            pid=os.getpid(), ok=result.returncode == 0, checked_at=datetime.now(UTC).isoformat()
        )
        with status.locked(write=True) as directory:
            status.write(directory, json.dumps(summary).encode())
        time.sleep(60)
    return {"paused": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--checkpoint-dir", required=True, type=Path)
    parser.add_argument("--analyze", action="store_true")
    parser.add_argument("--replay-short", action="store_true")
    parser.add_argument("--apply", action="store_true", required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--limit", type=int, default=20, choices=range(1, 21))
    args = parser.parse_args()
    if os.geteuid() == 0 or args.root.resolve(strict=True) != args.root:
        raise PermissionError("expected service uid and canonical path")
    if args.watch:
        if args.bundle is None:
            parser.error("watch requires the installed EAR bundle")
        return watch(args)
    data = args.root / "device/state/data"
    personal = args.root / "home/ear-portable/data/personal"
    subject = args.subject
    directory = AccountDirectory(data / "identity/accounts.json")
    with directory.device_admission(subject, prebound=False) as granted:
        if not granted:
            raise PermissionError("account disabled")
        root = personal / "resources" / subject
        policy = read(personal / "policy" / f"account-{subject}.json")
        system = read(personal / "policy/global.json")
        if policy.get("modules", {}).get("activity_notes", {}).get("enabled") is not True or any(
            system.get("modules", {}).get(mod, {}).get("enabled", True) is not True
            for mod in ("activity_notes", "activity")
        ):
            raise PermissionError("notes disabled")
        inbox = bind_material_source(data).account_inbox(subject)
        if inbox is None:
            return {"archives": 0}
        if args.bundle is not None:
            from ear_api import official_apps

            pins = official_apps.release_pins(args.bundle)
            if "activity_notes" in pins:
                items = official_apps._snapshot(args.root / "official", pins, restricted=True)
                official_apps._check(items)
                app = items["activity_notes"]
                if not app.enabled or not app.package.worker:
                    raise PermissionError("notes package disabled")
                official_apps._load_provider(app.package.worker)
        previous = read(args.checkpoint_dir / "progress.json", 32 << 20)
        analysis = args.analyze or "analysis_after_v2" in previous
        if (
            (not analysis or previous.get("analysis_after_v2") == previous.get("after"))
            and not args.replay_short
            and previous.get("subject") == subject
            and not previous["waiting"]
            and not previous["jobs"]
            and previous["after"] == inbox.high_watermark()
        ):
            return {"idle": True, "processed": len(previous["seen"])}
        from tools.desktop_dialogue_local import identity, run

        plan = read(root / "plan.json")
        if plan.get("subject") != subject:
            raise PermissionError("account mismatch")
        db = read(root / "database.json")
        reg = read(personal / "registry" / f"{subject}.json")
        (only,) = reg["account"]["bindings"]
        binding = Binding.model_validate(only)
        owner = read(root / "identities/api_user.json")
        worker = read(root / "identities/extraction.json")
        if (
            binding.subject != subject
            or binding.role != "user"
            or binding.storage_token.get_secret_value() != owner["token"]
        ):
            raise PermissionError("unverified user")
        dsn = make_conninfo(
            "",
            host=str(personal / "pg/run"),
            port=5432,
            dbname=db["database"],
            user=db["role"],
            password=plan["pg_password"],
            connect_timeout=3,
            options="-c lock_timeout=4000 -c statement_timeout=30000",
        )
        for record in (owner, worker):
            if identity(dsn, record["token"]).id != record["id"]:
                raise PermissionError("credential changed")
        before = identity(dsn, worker["token"])
        from contextlib import ExitStack

        with ExitStack() as stack:
            gateway = None
            if analysis:
                import httpx
                from ear_llm_gateway.client import GatewayClient

                gateway = stack.enter_context(
                    GatewayClient(
                        "http://localhost",
                        worker["token"],
                        transport=httpx.HTTPTransport(uds=str(root / "gateway.sock"), retries=0),
                    )
                )
            stats = run(
                inbox,
                dsn,
                binding,
                worker["token"],
                args.checkpoint_dir,
                gateway=gateway,
                limit=args.limit,
                replay_short=args.replay_short,
            )
        if identity(dsn, worker["token"]) != before:
            raise PermissionError("permission drift")
        return dict(stats, grants_restored=True)


if __name__ == "__main__":
    try:
        print(json.dumps(main()))
    except Exception as exc:
        import traceback

        print(
            json.dumps(
                dict(
                    error=type(exc).__name__,
                    at=[
                        f"{Path(x.filename).name}:{x.lineno}"
                        for x in traceback.extract_tb(exc.__traceback__)[-6:]
                    ],
                )
            )
        )
        raise SystemExit(1) from None
