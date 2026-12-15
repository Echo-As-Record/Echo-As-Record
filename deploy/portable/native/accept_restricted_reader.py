"""Run only in a fresh networkless test container with the named split archive."""

import argparse
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import zipfile
from contextlib import contextmanager
from pathlib import Path

from accept_restricted import RUNTIME, request, wait

ROOT = Path("/opt/ear-next")
BASE = Path("/var/lib/ear-next")
CMD = [ROOT / "python/bin/python3.12", "-IBS", ROOT / "restricted.py"]
PACKAGE = Path("/reader.earmod")
PORT = 18187
READER = "sequential_records"
ACTIVITY = "activity_notes"
CONTROLS = "/v1/settings/module-controls"
REGISTRY = BASE / "official"
SCRIPTS = {READER: "sequential-records.js", ACTIVITY: "activity-notes.js"}


def cli(*args, reject=False, user=0):
    result = subprocess.run(
        [*CMD, "module", *args],
        user=user,
        group=user,
        extra_groups=(),
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode != 0) == reject, result.stderr
    return result.stdout


def fixture_assets(packages):
    pins = json.loads((ROOT / "official-apps.json").read_bytes())
    assets = {}
    for name, path in packages.items():
        assert path.resolve(strict=True) == path and path.is_file()
        assert 0 < path.stat().st_size <= 8 * 1024 * 1024
        data = path.read_bytes()
        # Only inspect release-pinned fixture bytes, never unpack or execute them.
        assert hashlib.sha256(data).hexdigest() == pins[name]
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            assert json.loads(package.read("manifest.json"))["metadata"]["id"] == name
            assets[name] = package.read("web/" + SCRIPTS[name])
            if name == ACTIVITY:
                worker = json.loads(package.read("worker/manifest.json"))["metadata"]
                assert worker["id"] == "activity" and worker["category"] == "extraction"
                assert package.read(f"worker/ear_extraction-{worker['version']}-py3-none-any.whl")
    return assets


def fingerprint(packages):
    # Also reject a host that was already contaminated before the first launch.
    excluded = {READER, SCRIPTS[READER]}
    prefixes = ("ear_sequential_records",)
    if ACTIVITY in packages:
        excluded.update((ACTIVITY, SCRIPTS[ACTIVITY]))
        prefixes += ("ear_activity_notes", "ear_extraction", "ear-extraction-")
    value = hashlib.sha256()
    for path in sorted(ROOT.rglob("*")):
        assert path.name not in excluded and not path.name.startswith(prefixes), path
        assert path.suffix != ".earmod", path
        value.update(str(path.relative_to(ROOT)).encode() + b"\0")
        info = path.lstat()
        value.update(f"{info.st_mode}:{info.st_uid}:{info.st_gid}\0".encode())
        if path.is_symlink():
            value.update(os.readlink(path).encode())
        elif path.is_file():
            with path.open("rb") as f:
                value.update(hashlib.file_digest(f, "sha256").digest())
    return value.digest()


def api(token, path, *, status=200, method="GET", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    headers = {"Origin": f"http://127.0.0.1:{PORT}"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, None if body is None else json.dumps(body), headers)
        response = conn.getresponse()
        assert response.status == status, (path, response.status)
        return response.read()
    finally:
        conn.close()


def document(path, token=None, body=None):
    result = request(PORT, path, token, body)
    assert isinstance(result, dict), path
    return result


def enable(token, app):
    api(token, f"{CONTROLS}/{app}", method="PUT", body={"enabled": True, "expected_revision": 1})


def check_queries(token, app, visible):
    tail = "source-timeline" if app == READER else "timeline?limit=1"
    status = 200 if visible else 404
    legacy = api(token, f"/v1/{tail}", status=status)
    current = api(token, f"/v1/apps/{app}/{tail}", status=status)
    if visible:
        page = json.loads(current)
        assert page == json.loads(legacy)
        if app == READER:
            assert "audio_ref" in page["kinds"]
        else:
            assert page["items"] == []
    if app == ACTIVITY:
        notes = api(token, f"/v1/apps/{app}/records/artifact", status=status)
        if visible:
            assert json.loads(notes)["items"] == []


def check_read_only(token):
    # A valid confirmation must not become a task, even via the old feedback API.
    request_id = "01900000-0000-7000-8000-000000000001"
    interval = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:15:00Z"}
    route = f"{CONTROLS}/activity"
    api(token, route, status=404)
    api(
        token,
        route + "/actions/submit",
        method="POST",
        status=404,
        body={
            "request_id": request_id,
            "expected_revision": 1,
            "global_revision": 1,
            "confirm": True,
            "interval": interval,
        },
    )
    api(
        token,
        "/v1/feedback",
        method="POST",
        status=404,
        body={
            "request_id": request_id,
            "module": "extraction",
            "command": {"kind": "extract", "interval": interval},
        },
    )


def inspect_release(users, assets, preferences, *, enabled=(), disabled=()):
    for app, content in assets.items():
        # Assets are public at the instance level, never gated on one user's preference.
        path = f"/results/module-assets/{app}/"
        script = api(None, path + SCRIPTS[app], status=200 if app in enabled else 404)
        if app in enabled:
            assert script == content
        api(None, path + "manifest.json", status=404)
    for name in ("alpha", "bravo", "charlie"):
        token = users[name]
        settings = {row["id"]: row for row in document(CONTROLS, token)["modules"]}
        views = {row["id"]: row for row in document("/v1/web-views", token)["modules"]}
        if ACTIVITY in assets:
            assert "activity" not in settings and "activity" not in views
            assert not any("manual_extract_max_seconds" in row for row in views.values())
        for app in assets:
            installed = app in enabled or app in disabled
            saved = app in preferences.get(name, ())
            visible = app in enabled and saved
            assert (app in settings) == installed, (name, app, "installed")
            assert (app in views) == visible, (name, app, "visible")
            if installed:
                row = settings[app]
                assert row["enabled"] is saved and row["revision"] == (2 if saved else 1)
                assert row["effective_enabled"] is visible
                assert row.get("site_disabled", False) == (app in disabled)
                if app == ACTIVITY:
                    detail = document(f"{CONTROLS}/{app}", token)
                    assert "manual_task" not in detail
                    assert "manual_extract_max_seconds" not in detail
            if visible:
                assert views[app]["query_namespace"] is True
                assert views[app]["frontend"]["assets"] == [SCRIPTS[app]]
            check_queries(token, app, visible)
    if ACTIVITY in assets:
        check_read_only(users["bravo"])


@contextmanager
def running(users):
    child = subprocess.Popen(CMD)
    try:
        wait(child, lambda: document("/health/live") is not None)
        owner = json.loads((BASE / "home/ear-portable/handoff/owner.json").read_bytes())[
            "credential"
        ]
        if not users:
            for name in ("alpha", "bravo", "charlie", "delta", "echo"):
                token = document("/v1/settings/accounts", owner, {"subject": name})["credential"]
                users[name] = token
                document(RUNTIME, token, {})
        for name, token in users.items():
            wait(child, lambda token=token: document(RUNTIME, token)["state"] == "ready")
            assert document("/v1/me", token)["subject"] == name
        wait(
            child,
            lambda: (
                len(list((BASE / "home/ear-portable/data/personal/sockets").glob("*.sock")))
                == len(users)
            ),
        )
        yield
    finally:
        if child.poll() is None:
            child.terminate()
        assert child.wait(timeout=180) == 0


def install_disabled(app, package):
    cli("install", package)
    cli("install", package, reject=True)
    assert not json.loads(cli("info", app))["enabled"]
    slot = REGISTRY / (app + ".disabled")
    info = slot.lstat()
    assert (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) == (0, 10011, 0o100440, 1)
    assert slot.read_bytes() == package.read_bytes()
    slot.chmod(0o660)
    cli("enable", app, reject=True)
    slot.chmod(0o440)
    slot.write_bytes(package.read_bytes() + b"changed")
    cli("enable", app, reject=True)
    assert subprocess.run(CMD, capture_output=True, timeout=90).returncode != 0
    slot.write_bytes(package.read_bytes())


def activity_slot(package):
    (slot,) = REGISTRY.glob(ACTIVITY + ".enabled.*")
    assert re.fullmatch(r"activity_notes\.enabled\.[0-9a-f]{32}", slot.name)
    info = slot.lstat()
    assert (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) == (0, 10011, 0o100440, 1)
    assert slot.read_bytes() == package.read_bytes()
    return slot


def check_manual_lifecycle(users, package):
    # This fixture grants the two ports, not model credentials or any egress.
    # No recording runtime, evidence, paid call or background provider required.
    data = BASE / "home/ear-portable/data"
    grant = {
        "accept_new": True,
        "services": {"storage.transcript_extraction": 1, "model.generate": 1},
        "options": {"recording_profile": "local-" + "1" * 64},
    }
    with (data / "module-runtime.json").open("x") as f:
        os.fchmod(f.fileno(), 0o600)
        os.fchown(f.fileno(), 10011, 10011)
        json.dump({"version": 2, "modules": {"activity": grant}}, f)
    token = users["bravo"]
    route = CONTROLS + "/activity"
    interval = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:15:00Z"}
    values = {
        "allow_model_calls": True,
        "window_start": interval["start"],
        "window_end": interval["end"],
    }
    submit = {
        "request_id": "01900000-0000-7000-8000-000000000002",
        "module": "extraction",
        "command": {"kind": "extract", "interval": interval},
    }
    with running(users):
        assert document(route, token)["switch_owner"] == ACTIVITY
        api(
            token,
            route,
            method="PUT",
            body={"enabled": True, "expected_revision": 2, "values": values},
        )
        fid = document("/v1/feedback", token, submit)["feedback_id"]
        status = f"/v1/feedback/{fid}/status"
        api(users["alpha"], status, status=404)
    (ledger,) = data.rglob("manual.account-*.json")
    previous = ledger.read_bytes()
    original = activity_slot(package)
    cli("enable", ACTIVITY)
    assert activity_slot(package) == original
    with running(users):
        assert document(route, token)["manual_task"]["feedback_id"] == fid
        assert document("/v1/feedback", token, submit)["feedback_id"] == fid
    cli("uninstall", ACTIVITY)
    with running(users):
        check_read_only(token)
        assert document(status, token)["status"] == "pending"
        check_queries(users["alpha"], READER, True)
    cli("install", package)
    cli("enable", ACTIVITY)
    assert activity_slot(package) != original
    with running(users):
        row = document(route, token)
        assert row["values"] == values and row["revision"] == 3
        assert "request_id" not in row["manual_task"] and "feedback_id" not in row["manual_task"]
        api(token, "/v1/feedback", method="POST", body=submit, status=409)
        assert document(status, token)["status"] == "pending"
    assert ledger.read_bytes() == previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--activity",
        type=Path,
        metavar="PATH",
        help="also verify activity_notes on a dual split stock host without a recording runtime",
    )
    activity = parser.parse_args().activity
    if (
        not __debug__
        or os.getuid()
        or os.getenv("EAR_DISPOSABLE_CONTAINER") != "yes"
        or os.path.lexists(BASE)
        or not (ROOT / "official-apps.json").is_file()
        or not Path("/.dockerenv").is_file()
        or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}
    ):
        raise RuntimeError("requires fresh disposable test container")
    packages = {READER: PACKAGE}
    if activity is not None:
        assert not os.path.lexists(ROOT / "runtimes/recording_upload")
        grants = ROOT / "module-grants.json"
        if grants.exists():
            assert "activity" not in json.loads(grants.read_bytes())["modules"]
        packages[ACTIVITY] = activity.absolute()
    assets = fixture_assets(packages)
    before = fingerprint(packages)
    assert json.loads(cli("list")) == []
    for package in packages.values():
        cli("install", package, user=10011, reject=True)
    cli("install", Path("/etc/hosts"), reject=True)
    cli("enable", "../bad", reject=True)
    users = {}
    preferences = {}
    generation = None
    with running(users):
        inspect_release(users, assets, preferences)
        for package in packages.values():
            cli("install", package, reject=True)
    install_disabled(READER, PACKAGE)
    with running(users):
        inspect_release(users, assets, preferences, disabled={READER})
    cli("enable", READER)
    with running(users):
        cli("uninstall", READER, reject=True)
        enable(users["alpha"], READER)
        preferences["alpha"] = {READER}
        inspect_release(users, assets, preferences, enabled={READER})
    cli("disable", READER)
    with running(users):
        inspect_release(users, assets, preferences, disabled={READER})
    cli("uninstall", READER)
    assert not tuple(REGISTRY.iterdir())
    if activity is not None:
        install_disabled(ACTIVITY, packages[ACTIVITY])
    with running(users):
        inspect_release(users, assets, preferences, disabled={ACTIVITY} if activity else ())
    if activity is not None:
        cli("enable", ACTIVITY)
        generation = activity_slot(packages[ACTIVITY])
        assert list(REGISTRY.iterdir()) == [generation]
        with running(users):
            cli("uninstall", ACTIVITY, reject=True)
            enable(users["bravo"], ACTIVITY)
            preferences["bravo"] = {ACTIVITY}
            inspect_release(users, assets, preferences, enabled={ACTIVITY})
    cli("install", PACKAGE)
    cli("enable", READER)
    with running(users):
        if activity is not None:
            for app in packages:
                enable(users["charlie"], app)
            preferences["charlie"] = set(packages)
        inspect_release(users, assets, preferences, enabled=packages)
    if activity is not None:
        assert activity_slot(packages[ACTIVITY]) == generation
        cli("disable", ACTIVITY)
        with running(users):
            inspect_release(users, assets, preferences, enabled={READER}, disabled={ACTIVITY})
        cli("uninstall", ACTIVITY)
        assert list(REGISTRY.iterdir()) == [REGISTRY / (READER + ".enabled")]
        with running(users):
            inspect_release(users, assets, preferences, enabled={READER})
        cli("install", packages[ACTIVITY])
        cli("enable", ACTIVITY)
        assert activity_slot(packages[ACTIVITY]) != generation
        with running(users):
            inspect_release(users, assets, preferences, enabled=packages)
        assert not tuple(BASE.rglob("manual.account-*.json"))
        check_manual_lifecycle(users, packages[ACTIVITY])
    assert {row["id"]: row["enabled"] for row in json.loads(cli("list"))} == dict.fromkeys(
        packages, True
    )
    assert fingerprint(packages) == before
    print("restricted lifecycle, five accounts and immutable host verified:", *packages)


if __name__ == "__main__":
    main()
