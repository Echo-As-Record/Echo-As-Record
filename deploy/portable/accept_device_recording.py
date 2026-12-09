"""Disposable, local-only fixture for accept_devices.py --verify-recording.

NOT FOR PRODUCTION. This starts and stops its own native instance and retains
synthetic data and credentials under the initially empty, private temporary HOME.
"""

from __future__ import annotations

import json
import os
import runpy
import socket
import sqlite3
import stat
import subprocess
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path


def _require(ok):
    if not ok:
        raise ValueError("invalid disposable recording acceptance state")


def _write_new(path, data):
    with os.fdopen(
        os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), "wb"
    ) as out:
        out.write(data)


def _home(ear: Path) -> Path:
    home = Path(os.environ["HOME"])
    _require(
        ear.is_absolute()
        and ear.resolve(strict=True) == ear
        and ear.name == "ear"
        and ear.is_file()
        and (ear.parent / "device-packages").is_dir()
        and home.is_absolute()
        and home.resolve(strict=True) == home
        and any(
            home.is_relative_to(parent) and home != parent
            for parent in (Path("/tmp"), Path("/var/tmp"))
        )
        and not any(os.environ.get(f"XDG_{key}_HOME") for key in ("CONFIG", "DATA", "STATE"))
        and not any(
            os.environ.get(key) for key in ("EAR_PORT", "EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN")
        )
    )
    info = home.lstat()
    _require(
        info.st_uid == os.getuid()
        and info.st_mode == stat.S_IFDIR | 0o700
        and not any(home.iterdir())
    )
    return home


class Recording:
    owner: dict

    def __init__(self, args, home, stack):
        self.home, self.stack = home, stack
        self.ear, self.port = args.restart_ear, args.port
        self.env = {"HOME": str(home), "PATH": ""}
        self.data = home / ".local/share/ear-portable/data"
        self.helpers = runpy.run_path(
            str(Path(__file__).resolve().parents[2] / "tests/test_portable_module_audio.py")
        )
        self.job = None

    def command(self, action):
        subprocess.run(
            [self.ear, action],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        )

    def before(self, step, browser, subject, token):
        import httpx

        self.lane = self.data / "personal/resources" / subject
        self.http = self.stack.enter_context(
            httpx.Client(
                base_url=f"http://127.0.0.1:{self.port}",
                trust_env=False,
                timeout=8,
                headers={"Authorization": "Bearer " + token},
                limits=httpx.Limits(max_keepalive_connections=0),
            )
        )
        step(browser, "personal_recording")
        self.old = self.helpers["_upload"](step, browser, self.home, 101, "2000-01-02T01:00")
        self.helpers["_verify"](self.http, self.old)
        _require(not self.helpers["_activated"](self.lane))

    def activate(self):
        # Generate the fixture in a newly allocated directory. Publish the final
        # authorization exactly once; never overwrite a runtime or user file.
        fixture = self.home / "fixture"
        fixture.mkdir(mode=0o700)
        python = self.ear.parent / "python/bin/python3.12"
        self.helpers["_configure"](self.stack, fixture, fixture, python)
        config = json.loads((fixture / "module-runtime.json").read_bytes())
        config["modules"]["recording_upload"]["materials"] = True
        _write_new(self.data / "module-runtime.json", json.dumps(config).encode())
        self.command("restart")
        deadline = time.monotonic() + 45
        while not self.helpers["_activated"](self.lane):
            _require(time.monotonic() < deadline)
            time.sleep(0.2)
        state = json.loads(os.getxattr(self.lane, "user.ear-recording-v1", follow_symlinks=False))
        _require(
            state["subject"] == self.lane.name
            and state["after"] == 1
            and state["materials"]["after"] == 0
        )
        self.helpers["_verify"](self.http, self.old)
        print(
            "PASS: WebUI opted in; old Web upload untouched; empty device cutoff established",
            flush=True,
        )

    def verify(self, receipt):
        # Prove SDK receipt -> admitted job by metadata only. The result must
        # come from the ordinary user's authenticated Storage-backed projection.
        base = self.helpers["UPLOAD"]
        deadline = time.monotonic() + 60
        while True:
            response = self.http.get(base)
            _require(response.status_code == 200)
            view = response.json()
            rows = view["items"]
            _require(
                view["enabled"] is True
                and len(rows) in (1, 2)
                and self.old == base + "/" + rows[-1]["id"]
            )
            if len(rows) == 2:
                _require(rows[0]["state"] in {"queued", "processing", "committing", "succeeded"})
                if rows[0]["state"] == "succeeded":
                    break
            _require(time.monotonic() < deadline)
            time.sleep(0.2)
        job = rows[0]["id"]
        _require(self.job in (None, job) and rows[0]["attempts"] == 1)
        self.job = job
        path = self.lane / "spool/intake.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            matches = db.execute(
                "SELECT job_id FROM source_bindings WHERE source='source_material' "
                "AND source_id=? AND collection_channel_id LIKE 'phone:%'",
                ("source-material-v1:" + receipt,),
            ).fetchall()
            _require(matches == [(job,)])
        result = self.http.get(base + "/" + job + "/result")
        _require(result.status_code == 200)
        projection = result.json()
        _require(
            [item["text"] for item in projection["transcript"]["items"]]
            == ["synthetic waveform 202"]
        )
        _require(
            [item["label"] for item in projection["ambient"]["items"]] == ["synthetic ambient 202"]
        )
        self.helpers["_verify"](self.http, self.old)
        print(
            "PASS: SDK receipt linked to one Storage result; transcript and ambient verified",
            flush=True,
        )


@contextmanager
def disposable(args):
    if not isinstance(args.restart_ear, Path) or args.isolated_bridge or args.ephemeral_bind:
        raise ValueError("recording verification requires a disposable native release")
    _require(__debug__)
    home = _home(args.restart_ear)
    with ExitStack() as stack:
        fixture = Recording(args, home, stack)
        with socket.socket() as probe, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            probe.bind(("127.0.0.1", args.port))
            udp.bind(("127.0.0.1", 0))
            bind = udp.getsockname()[1]
        config = home / ".config/ear-portable"
        config.parent.mkdir(mode=0o700)
        config.mkdir(mode=0o700)
        _write_new(
            config / "config.toml",
            (
                f'[server]\nport = {args.port}\nexternal_origin = "https://ear.example.test"\n'
                f'[devices]\nbind = "127.0.0.1:{bind}"\n'
            ).encode(),
        )
        fixture.command("start")
        try:
            handoff = home / ".local/state/ear-portable/handoff/owner.json"
            _require(
                handoff.resolve(strict=True) == handoff
                and handoff.stat().st_mode == stat.S_IFREG | 0o600
            )
            fixture.owner = json.loads(handoff.read_bytes())
            yield fixture
        finally:
            fixture.command("stop")
