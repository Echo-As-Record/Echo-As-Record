"""Offline, data-preserving API switch for a reviewed single-file settings UI release.

The operator fences the documented ingress + account controllers before switch/undo.
No root operations, service discovery, data restore or forced removal are performed here.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

# ruff: noqa: E402 -- isolated (-I) runner imports only its own deployment package.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import install as core
from fresh_docker_target import capture_fresh_docker
from lifecycle_profile import PROFILE
from offline_execution_lock import acquire_fresh_lock, fresh_lock_fields
from ui_release_receipts import apply, snapshot

need = core.require
DIGEST = r"[0-9a-f]{64}"


def private_dir(path):
    s = path.lstat()
    need(
        path == path.resolve(strict=True)
        and stat.S_ISDIR(s.st_mode)
        and (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) == (os.getuid(), os.getgid(), 0o700),
        "untrusted release directory",
    )


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Engine:
    def __init__(self, root, receipt):
        self.pin = receipt["docker"]
        self.fields = self.pin["target"]
        self.cli = root / "host/docker-client/docker"
        self.sock = Path(receipt["site"]["docker_socket"])
        self.prefix = [
            str(self.cli),
            "--config",
            "/proc/self/fd",
            "--host",
            "unix://" + str(self.sock),
        ]
        self.check()
        with self.cli.open("rb") as f:
            need(
                hashlib.file_digest(f, "sha256").hexdigest() == self.pin["binary_sha256"],
                "Docker binary drift",
            )
        need(
            self("info", "--format", "{{.Name}}") == socket.gethostname(),
            "unexpected Docker daemon",
        )
        need(
            "name=rootless" in json.loads(self("info", "--format", "{{json .SecurityOptions}}")),
            "not the rootless daemon",
        )

    def check(self):
        need(capture_fresh_docker(self.cli, self.sock) == self.fields, "Docker target drift")

    def __call__(self, *args, data=None):
        self.check()
        out = core.run(
            [*self.prefix, *args],
            data=data,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(Path.home()),
                "LANG": "C",
                "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
            },
        )
        self.check()
        return out

    def inspect(self, cid):
        return json.loads(self("inspect", "--type=container", cid))[0]


def create_api(d, root, name, image, oom_score):
    need(type(oom_score) is int and 0 <= oom_score <= 1000, "unsupported OOM priority")
    mapped = root / "private/mapped"
    mounts = [
        a for n in core.DIRS for a in core.mount(mapped / n, "/ear-c32/" + n, n == "api-config")
    ]
    return d(
        "create",
        "--pull=never",
        *core.BASE,
        "--memory=512m",
        f"--oom-score-adj={oom_score}",
        "--restart=no",
        "--label=ear.fresh.generation=" + name,
        "--name",
        name + "-ui-" + image[7:23],
        "--user=10001:10001",
        "--env=EAR_API_ACCOUNT_PURGE=1",
        "--env=EAR_API_LIFECYCLE_PROFILE=" + PROFILE,
        "--entrypoint",
        core.PY,
        *mounts,
        *core.mount(root / "private/storage-sockets", "/ear-c32/storage-sockets", True),
        "--health-cmd=" + core.HC,
        "--health-interval=3s",
        image,
        "-I",
        "-B",
        "-c",
        core.SERVE,
        "serve-multiuser",
        "--config",
        core.API_CONFIG,
    )


def twins(a, b):
    """Permit only Docker-generated IDs, OCI image reference and controlled restart policy."""
    for item in (a, b):
        need(item["Config"]["Hostname"] == item["Id"][:12], "unexpected API hostname")
        # Rootless Docker reports an enabled OOM killer as false on create, null after start.
        flag = item["HostConfig"]["OomKillDisable"]
        need(flag is False or flag is None, "unexpected disabled OOM killer")
        p = item["HostConfig"]["RestartPolicy"]
        need(
            p in ({"Name": n, "MaximumRetryCount": 0} for n in ("unless-stopped", "no")),
            "unexpected restart policy",
        )
    for group, ignored in [
        ("Config", {"Hostname", "Image"}),
        ("HostConfig", {"RestartPolicy", "OomKillDisable"}),
    ]:
        need(
            {k: v for k, v in a[group].items() if k not in ignored}
            == {k: v for k, v in b[group].items() if k not in ignored},
            group + " differs between API containers",
        )
    need(
        sorted(a["Mounts"], key=lambda m: m["Destination"])
        == sorted(b["Mounts"], key=lambda m: m["Destination"])
        and len(a["Mounts"]) == 7
        and a["Args"] == b["Args"]
        and a["Path"] == b["Path"],
        "mount or entrypoint mismatch",
    )


def fence(name):
    def prop(user, unit, p):
        return core.run(
            [
                "/usr/bin/systemctl",
                *(["--user"] if user else []),
                "show",
                "--property=" + p,
                "--value",
                unit,
            ]
        )

    for user, unit, persistent in [
        (False, base + suffix, suffix == ".socket")
        for base in (name + "-web", "ear-fresh-private-web", "ear-fresh-web-origin")
        for suffix in (".socket", ".service")
    ] + [
        (True, name + "-accounts.service", True),
        (True, name + "-purge.timer", True),
        (True, name + "-purge.service", False),
    ]:
        need(
            prop(user, unit, "LoadState") == "loaded"
            and prop(user, unit, "ActiveState") == "inactive",
            "maintenance fence missing: " + unit,
        )
        if persistent:
            need(
                prop(user, unit, "UnitFileState") == "disabled",
                "fence must survive reboot: " + unit,
            )


@contextmanager
def locks(root, receipt, maintenance):
    with ExitStack() as clean:
        if maintenance:
            lock = acquire_fresh_lock(root / "host", receipt["lock"])
            if lock is None:
                raise ValueError("generation is busy")
            clean.callback(os.close, lock)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        clean.callback(os.close, fd)
        fcntl.flock(fd, (fcntl.LOCK_EX if maintenance else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        if maintenance:
            sd = root / "host/slot"
            private_dir(sd)
            sl = os.open(sd / "slot.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            clean.callback(os.close, sl)
            fcntl.flock(sl, fcntl.LOCK_EX | fcntl.LOCK_NB)
            s = os.fstat(sl)
            need(
                stat.S_ISREG(s.st_mode)
                and s.st_nlink == 1
                and s.st_uid == os.getuid()
                and stat.S_IMODE(s.st_mode) == 0o600
                and core.read_private(sd / "slot.json")["pending"] is None,
                "unresolved fair-slot claim",
            )
        yield


def healthy(d, cid):
    for _ in range(65):
        state = d.inspect(cid)["State"]
        need(state["Running"] and not state["OOMKilled"], "API process not running")
        if state["Health"]["Status"] == "healthy":
            return
        time.sleep(1)
    raise ValueError("API health timeout; leave maintenance fences closed")


def pinned_states(d, snap):
    states = [d.inspect(cid) for cid, _ in (snap["old"], snap["new"])]
    for item, pair in zip(states, (snap["old"], snap["new"]), strict=True):
        need([item["Id"], item["Image"]] == pair, "unexpected API identity")
        need(
            item["State"]["Status"] in ("running", "created", "exited")
            and not item["State"]["OOMKilled"],
            "unexpected API lifecycle state",
        )
    twins(*states)
    need(sum(bool(s["State"]["Running"]) for s in states) <= 1, "concurrent API writers")
    return states


def transfer(d, root, name, snap, forward):
    """May be repeated under a persistent fence after interruption; identities are WAL-bound."""
    active = name + "-api"
    parks = [name + "-retired-" + snap["old"][0][:16], name + "-ui-" + snap["new"][1][7:23]]
    source, target = (0, 1) if forward else (1, 0)
    states = pinned_states(d, snap)
    for i, s in enumerate(states):
        need(s["Name"] in ("/" + active, "/" + parks[i]), "API name drift")
    s, t = states[source], states[target]
    if s["HostConfig"]["RestartPolicy"]["Name"] != "no":
        d("update", "--restart=no", s["Id"])
    if s["State"]["Running"]:
        need(s["Name"] == "/" + active, "unexpected running source")
        d("stop", "--time=-1", s["Id"])  # unbounded graceful drain, never SIGKILL on timeout
    s = d.inspect(s["Id"])
    need(
        not s["State"]["Running"]
        and s["HostConfig"]["RestartPolicy"]["Name"] == "no"
        and (
            s["State"]["Status"] == "created"
            or (
                s["State"]["Status"] == "exited"
                and not s["State"]["OOMKilled"]
                and s["State"]["ExitCode"] in (0, 143)
            )
        ),
        "unconfirmed source shutdown",
    )
    if s["Name"] == "/" + active:
        d("rename", s["Id"], parks[source])
    if t["Name"] != "/" + active:
        need(not t["State"]["Running"], "unexpected running successor")
        d("rename", t["Id"], active)
    apply(root, snap, forward=forward)
    states = pinned_states(d, snap)
    need(
        states[target]["Name"] == "/" + active and not states[source]["State"]["Running"],
        "unexpected split after rebind",
    )
    if not states[target]["State"]["Running"]:
        d("start", t["Id"])
    healthy(d, t["Id"])


def execute(a):
    from ui_release_image import build_image
    from ui_release_probe import live_probe

    os.umask(0o077)
    root = a.state
    private_dir(root)
    private_dir(root / "host")
    need(
        root.parent == Path.home()
        and os.getuid() == os.getgid() == 1000
        and re.fullmatch(DIGEST, a.asset_sha)
        and re.fullmatch(DIGEST, a.old_asset_sha)
        and a.old_asset_sha != a.asset_sha,
        "invalid release scope",
    )
    need(
        re.fullmatch(DIGEST, a.old_container) and re.fullmatch("sha256:" + DIGEST, a.old_image),
        "invalid base identity",
    )
    old = [a.old_container, a.old_image]
    initial = core.read_private(root / "installed.json")
    fresh_lock_fields(root / "host", initial["lock"])
    name = initial["site"]["name"]
    need(
        initial["site"]["lifecycle_profile"] == PROFILE
        and name == "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12],
        "not the registered site",
    )
    d = Engine(root, initial)
    wal = root / "host" / ("ui-release-" + a.asset_sha)
    maintenance = a.action not in ("stage", "precheck")
    if maintenance:
        fence(name)
    with locks(root, initial, maintenance):
        receipt = core.read_private(root / "installed.json")
        need(initial == receipt, "receipt changed while acquiring locks")
        if a.action in ("stage", "precheck"):
            need(receipt["containers"]["api"] == old, "base already changed")
            status = live_probe(root, d, core, old, a.old_asset_sha)
            if a.action == "precheck":
                return {"stage": "precheck", "status": status}
            if not isinstance(a.js, Path) or os.path.lexists(wal):
                raise ValueError("missing JS or already staged; do not adopt partial releases")
            wal.mkdir(mode=0o700)
            fsync_dir(wal.parent)
            d.check()
            image = build_image(d.prefix, a.old_image, a.js, a.asset_sha, scratch=wal)
            d.check()
            oom_score = d.inspect(old[0])["HostConfig"]["OomScoreAdj"]
            new = [create_api(d, root, name, image, oom_score), image]
            snap = snapshot(root, old, new)
            states = pinned_states(d, snap)
            need(
                states[0]["State"]["Running"]
                and states[1]["State"]["Status"] == "created"
                and states[1]["HostConfig"]["RestartPolicy"]["Name"] == "no",
                "invalid staged API",
            )
            core.write_new(
                wal / "transaction.json",
                dict(snapshot=snap, asset=a.asset_sha, previous=a.old_asset_sha),
            )
            return {"stage": "prepared", "candidate": new}
        private_dir(wal)
        record = core.read_private(wal / "transaction.json")
        snap = record["snapshot"]
        need(
            record["asset"] == a.asset_sha
            and record["previous"] == a.old_asset_sha
            and snap["old"] == old
            and snap["root"] == str(root),
            "wrong transaction",
        )
        need(
            not os.path.lexists(wal / "released.json"),
            "release boundary passed; do not restore a pre-release state",
        )
        baseline = wal / "baseline.json"
        if not os.path.lexists(baseline):
            need(a.action == "switch", "no switch has begun")
            before = live_probe(root, d, core, old, a.old_asset_sha)
            core.write_new(baseline, before)
        baseline_data = core.read_private(baseline)
        rollback = wal / "undo.json"
        if a.action == "undo" and not os.path.lexists(rollback):
            core.write_new(rollback, {"direction": "old"})
        reverse = os.path.lexists(rollback)
        need(not reverse or a.action in ("undo", "release"), "rollback already selected")
        selected, digest = (old, a.old_asset_sha) if reverse else (snap["new"], a.asset_sha)
        if a.action != "release":
            transfer(d, root, name, snap, not reverse)
        result = live_probe(root, d, core, selected, digest)
        need(
            result == baseline_data, "read-only data or service census changed; keep fences closed"
        )
        if a.action == "release":
            s = pinned_states(d, snap)
            idx = 0 if reverse else 1
            need(
                s[idx]["Name"] == "/" + name + "-api"
                and s[idx]["State"]["Running"]
                and not s[1 - idx]["State"]["Running"]
                and s[1 - idx]["HostConfig"]["RestartPolicy"]["Name"] == "no",
                "inactive API not safely parked",
            )
            d("update", "--restart=unless-stopped", selected[0])
            need(
                d.inspect(selected[0])["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped",
                "restart policy readback failed",
            )
            core.write_new(wal / "released.json", {"api": selected, "asset": digest})
        return {"stage": a.action, "selected": selected, "census": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("precheck", "stage", "switch", "undo", "release"))
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--old-container", required=True)
    parser.add_argument("--old-image", required=True)
    parser.add_argument("--old-asset-sha", required=True)
    parser.add_argument("--asset-sha", required=True)
    parser.add_argument("--js", type=Path)
    try:
        print(json.dumps(execute(parser.parse_args()), sort_keys=True))
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(f"ui-release: {exc}") from None


if __name__ == "__main__":
    main()
