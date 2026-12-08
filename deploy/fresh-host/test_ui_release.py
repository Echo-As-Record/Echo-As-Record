"""Exercise outage recovery at every mutating step without a daemon or a real account."""

import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "ui_switch", Path(__file__).with_name("ui_release.py")
)
assert spec and spec.loader
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


class Crash(Exception):
    pass


class Engine:
    def __init__(self):
        self.snap = {
            "old": ["a" * 64, "sha256:" + "c" * 64],
            "new": ["b" * 64, "sha256:" + "d" * 64],
        }
        self.rows = {}
        self.receipt = False
        self.calls = 0
        self.crash = None
        for i, (cid, img) in enumerate(self.snap.values()):
            self.rows[cid] = {
                "Id": cid,
                "Image": img,
                "Name": "/ear-site-" + ("api" if not i else "ui-" + img[7:23]),
                "Args": ["run"],
                "Path": "python",
                "Mounts": [{"Destination": str(n)} for n in range(7)],
                "State": {
                    "Status": "running" if not i else "created",
                    "Health": {"Status": "healthy"},
                    "Running": not i,
                    "OOMKilled": False,
                    "ExitCode": 0,
                },
                "Config": {"Hostname": cid[:12], "Image": img},
                "HostConfig": {
                    "OomScoreAdj": 200,
                    "OomKillDisable": False if i else None,
                    "RestartPolicy": {
                        "Name": "no" if i else "unless-stopped",
                        "MaximumRetryCount": 0,
                    },
                },
            }

    def inspect(self, cid):
        return copy.deepcopy(self.rows[cid])

    def point(self):
        self.calls += 1
        if self.crash == self.calls:
            raise Crash

    def apply(self, root, snap, forward):
        assert snap == self.snap
        self.receipt = forward
        self.point()

    def __call__(self, cmd, *args):
        cid = args[0] if cmd == "rename" else args[-1]
        r = self.rows[cid]
        if cmd == "stop":
            assert args[0] == "--time=-1" and r["HostConfig"]["RestartPolicy"]["Name"] == "no"
            r["State"].update(Running=False, Status="exited")
        elif cmd == "update":
            r["HostConfig"]["RestartPolicy"]["Name"] = args[0].split("=")[1]
        elif cmd == "rename":
            assert not r["State"]["Running"] and all(
                s["Name"] != "/" + args[1] for s in self.rows.values()
            )
            r["Name"] = "/" + args[1]
        elif cmd == "start":
            assert not any(s["State"]["Running"] for s in self.rows.values())
            assert cid == self.snap["new" if self.receipt else "old"][0]
            r["State"].update(Running=True, Status="running")
        else:
            raise AssertionError(cmd)
        self.point()


@pytest.mark.parametrize("step", range(1, 7))
@pytest.mark.parametrize("forward", [True, False])
def test_interrupted_switch_can_finish_or_undo(monkeypatch, step, forward):
    d = Engine()
    monkeypatch.setattr(ui, "apply", d.apply)
    d.crash = step
    with pytest.raises(Crash):
        ui.transfer(d, None, "ear-site", d.snap, True)
    d.crash = None
    ui.transfer(d, None, "ear-site", d.snap, forward)
    selected = d.snap["new" if forward else "old"][0]
    assert d.rows[selected]["State"]["Running"] and d.rows[selected]["Name"] == "/ear-site-api"
    assert d.receipt == forward
    assert sum(s["State"]["Running"] for s in d.rows.values()) == 1


@pytest.mark.parametrize(
    "problem",
    ["oom", "oom-disable", "oom-adj", "mount", "two-live", "policy", "name", "image", "hostconfig"],
)
def test_preflight_drift_never_mutates(monkeypatch, problem):
    d = Engine()
    monkeypatch.setattr(ui, "apply", d.apply)
    row = d.rows[d.snap["new"][0]]
    if problem == "oom":
        row["State"]["OOMKilled"] = True
    if problem == "oom-disable":
        row["HostConfig"]["OomKillDisable"] = True
    if problem == "oom-adj":
        row["HostConfig"]["OomScoreAdj"] = 0
    if problem == "mount":
        row["Mounts"].pop()
    if problem == "two-live":
        row["State"].update(Running=True, Status="running")
    if problem == "policy":
        row["HostConfig"]["RestartPolicy"]["Name"] = "always"
    if problem == "name":
        row["Name"] = "/foreign"
    if problem == "image":
        row["Image"] = d.snap["old"][1]
    if problem == "hostconfig":
        row["HostConfig"]["Privileged"] = True
    with pytest.raises(ValueError):
        ui.transfer(d, None, "ear-site", d.snap, True)
    assert d.calls == 0
