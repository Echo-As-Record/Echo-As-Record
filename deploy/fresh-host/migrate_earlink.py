#!/usr/bin/env python3
"""One-way upgrade of an admitted, quiescent account-purge-v1 to managed EarLink.

The operator supplies and fences the exact source. Only this offline CLI may migrate;
verify/bootstrap/UI release never infer or repair a lifecycle conversion. The prior
API, rootfs, authorization, all business data and completed purge receipts are kept.
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import device_install
import earlink_cutover as cut
import install as core
import lifecycle_profile as life
import ui_release as ui
from offline_execution_lock import fresh_lock_fields
from ui_release_probe import live_probe

WAL = "earlink-migration.json"
DONE = "earlink-migration-prepared.json"


# One reviewed system-manager topology, not an operator-provided allowlist.
_PRIVATE_WEB = "ear-fresh-private-web"
_SYSTEM_UNITS = Path("/etc/systemd/system")
_PRIVATE_RUN = Path("/home/aytony/ear-live-v2/private/mapped/api-run")
_PRIVATE_TARGET = "/run/ear-fresh-private-target"
# Per unit: the only drop-in leaf, SHA-256 of the base fragment and of the drop-in.
_PRIVATE_PINS = {
    ".socket": (
        "origin-hop-group.conf",
        "1e7439a2ff53a75c43dde98d286cdd29a783416e155a4c61d7e7ec7340643164",
        "8c08929427bfee23a8bc32f38b4b56ef74aca21cd8372f8eb554a1d5a3ae9125",
    ),
    ".service": (
        "60-live-v2.conf",
        "ddb0fd9738b7ce75c8d061b4842ff186e73afa64aaf16999b531f146f71c1152",
        "d514a9c330e2e17fc0a17346172006c486d54654531d8dab049c79e975887445",
    ),
}


def _root_pin(path, digest):
    # Walk from / outward. A symlink or a non-root writer anywhere is not the reviewed tree.
    for parent in reversed(path.parents):
        s = parent.lstat()
        cut.need((s.st_uid, s.st_gid, s.st_mode) == (0, 0, stat.S_IFDIR | 0o755))
    s = path.lstat()
    cut.need((s.st_uid, s.st_gid, s.st_mode, s.st_nlink) == (0, 0, stat.S_IFREG | 0o644, 1))
    cut.need(s.st_size <= 1024 and cut.digest(path.read_bytes()) == digest)


def _no_private_overrides():
    # A stale or unloaded pair must not enter the stock branch while a local override remains.
    for suffix in _PRIVATE_PINS:
        folder = _SYSTEM_UNITS / (_PRIVATE_WEB + suffix + ".d")
        try:
            info = folder.lstat()
        except FileNotFoundError:
            continue
        cut.need(
            stat.S_ISDIR(info.st_mode) and not any(p.suffix == ".conf" for p in folder.iterdir())
        )


def _private_pair(root, states):
    source = root / "private/mapped/api-run"
    cut.need(source == _PRIVATE_RUN and source.resolve(strict=True) == source and source.is_dir())
    for suffix, v in states:
        leaf, base_pin, drop_pin = _PRIVATE_PINS[suffix]
        unit = _PRIVATE_WEB + suffix
        fragment = _SYSTEM_UNITS / unit
        drop = _SYSTEM_UNITS / (unit + ".d") / leaf
        cut.need(v["FragmentPath"] == str(fragment) and v["DropInPaths"] == str(drop))
        _root_pin(fragment, base_pin)
        _root_pin(drop, drop_pin)
        cut.need(list(drop.parent.iterdir()) == [drop])
        if suffix == ".socket":
            cut.need(v["SocketMode"] == "0660" and v["SocketGroup"] == "ear-fresh-web-hop")
        else:
            cut.need(
                v["UnitFileState"] == "static"
                and v["BindReadOnlyPaths"] == f"{source}:{_PRIVATE_TARGET}:rbind"
            )


def _state(unit, user):
    keys = [
        "Id",
        "LoadState",
        "ActiveState",
        "SubState",
        "UnitFileState",
        "FragmentPath",
        "DropInPaths",
        "NeedDaemonReload",
        "Job",
    ]
    if not user and unit == _PRIVATE_WEB + ".socket":
        keys.extend(["SocketMode", "SocketGroup"])
    if not user and unit == _PRIVATE_WEB + ".service":
        keys.append("BindReadOnlyPaths")
    p = subprocess.run(
        [
            "/usr/bin/systemctl",
            *(["--user"] if user else []),
            "show",
            "--all",
            "--property=" + ",".join(keys),
            unit,
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=15,
    )
    cut.need(p.returncode in (0, 4))
    lines = p.stdout.splitlines()
    fields = dict(line.split("=", 1) for line in lines)
    cut.need(
        len(lines) == len(keys)
        and set(fields) == set(keys)
        and fields["Id"] == unit
        and (p.returncode == 0 or fields["LoadState"] == "not-found")
        and fields["NeedDaemonReload"] == "no"
        and not fields["Job"]
        and fields["ActiveState"] == "inactive"
        and fields["SubState"] == "dead"
    )
    return fields


def fence(name, root):
    """Both halves of each optional gateway must be proven absent or durably fenced."""
    for base, suffixes, user, optional in [
        (name + "-web", (".socket", ".service"), False, False),
        (_PRIVATE_WEB, (".socket", ".service"), False, True),
        ("ear-fresh-web-origin", (".socket", ".service"), False, True),
        (name + "-accounts", (".service",), True, False),
        (name + "-purge", (".timer", ".service"), True, False),
    ]:
        states = [(s, _state(base + s, user)) for s in suffixes]
        overrides = any(v["DropInPaths"] for _, v in states)
        if base == _PRIVATE_WEB and not overrides:
            _no_private_overrides()
        if optional and all(v["LoadState"] == "not-found" for _, v in states):
            cut.need(
                all(
                    not any(v[k] for k in ("FragmentPath", "UnitFileState", "DropInPaths"))
                    for _, v in states
                )
            )
            continue
        for suffix, v in states:
            cut.need(v["LoadState"] == "loaded" and v["FragmentPath"])
            if suffix in (".socket", ".timer") or base == name + "-accounts":
                cut.need(v["UnitFileState"] == "disabled")
            else:
                cut.need(v["UnitFileState"] in ("disabled", "static"))
        if overrides:
            cut.need(optional and not user and base == _PRIVATE_WEB)
            _private_pair(root, states)


def preflight(root, d, rec, opts):
    host = root / "host"
    name = rec["site"]["name"]
    old = opts["old_api"]
    image = opts["api_image"]
    worker = opts["worker_image"]
    cut.need(
        life.device_free_site(rec["site"])
        and rec["containers"]["api"] == old
        and core.origin(rec["site"]["external_origin"])
    )
    core.check_live(d, name + "-api", old[0], old[1], name, life.PROFILE)
    b = core.read_private(host / "binding.json")
    cut.need(b["device_never_generation"] == opts["old_generation"])
    cut.need(fresh_lock_fields(host, b) == rec["lock"])
    scripts = cut.planned_scripts(root, opts["old_seal_sha"])
    cut.need(life.verify_genesis(root, d, core, old[0], admitted=True) == opts["old_generation"])
    cfg = core.config(rec["site"])
    cut.need(cut.digest(cut.blob(cfg)) == b["api_config_sha256"])
    for key in ("device-worker.json", "device-images", "device-manager"):
        cut.need(not os.path.lexists(host / key))
    cut.need(
        not os.path.lexists(root / "private/device-exchange")
        and all(
            not os.path.lexists(root / "private/mapped" / p)
            for p in ("device-rpc", "layout-config")
        )
    )
    unit, _ = device_install.manager_unit(root, name)
    cut.need(core.user_unit_absent(unit.name) and not os.path.lexists(unit))
    cut.need(
        not d("network", "ls", "--filter", "name=^" + name + "-device$", "-q")
        and not d("ps", "-aq", "--filter", "name=^/" + name + "-device-")
    )
    # The read-only stock census pairs completed journals with completed rows, and rejects
    # partial purge/init, unknown host lanes, standby, a missing service or a foreign owner.
    static = d(
        "exec",
        "--user=10001:10001",
        old[0],
        core.PY,
        "-IB",
        "-c",
        "import hashlib,ear_api;from pathlib import Path;"
        "p=Path(ear_api.__file__).parent/'static/results-settings.js';"
        "print(hashlib.sha256(p.read_bytes()).hexdigest())",
    )
    live_probe(root, d, core, old, static)
    cut.need(device_install.image(d, root, core, worker) == worker)
    device_install.require_managed_image(d, core, worker)
    inf = json.loads(d("image", "inspect", image))[0]
    env = inf["Config"].get("Env") or []
    cut.need(
        inf["Id"] == image
        and inf["Config"]["User"] == "10001:10001"
        and not inf["Config"].get("Volumes")
        and not any(
            k.partition("=")[0]
            in core._DEVICE_KEYS | {"EAR_API_ACCOUNT_PURGE", "EAR_API_LIFECYCLE_PROFILE"}
            for k in env
        )
    )
    d(
        "run",
        "--rm",
        "--pull=never",
        *core.BASE,
        "--user=10001:10001",
        "--entrypoint",
        core.PY,
        image,
        "-IB",
        "-c",
        "import qrcode; from ear_api.device_never import migrate,genesis;"
        "from ear_api.device_socket import SocketExchange;"
        "assert callable(SocketExchange.require_ready)",
    )
    # Check paths from inside the old non-root API namespace; a PermissionError on
    # a mapped directory is not absence. Only a fixed boolean crosses this seam.
    code = """from pathlib import Path
for p in ['/ear-c32/api-run/device-module','/ear-c32/api-config/device-socket.json']:
 try: Path(p).lstat()
 except FileNotFoundError: continue
 raise ValueError
"""
    d("exec", "--user=10001:10001", old[0], core.PY, "-IB", "-c", code)
    stamp = core.read_private(host / "purge-service.json")
    intent = core.read_private(host / "purge-service.intent")
    expect = dict(
        version=1,
        profile=life.PROFILE,
        generation=opts["old_generation"],
        api=old[0],
        units={k: cut.digest(v.encode()) for k, v in life.descriptors(root, name).items()},
    )
    cut.need(
        stamp == intent == expect
        and core.read_private(host / "account-service.json")
        == {"version": 1, "unit": name + "-accounts.service", "scope": "account-only"}
    )
    for k, v in life.descriptors(root, name).items():
        p = Path.home() / ".config/systemd/user" / k
        cut.need(p.resolve(strict=True) == p and p.read_text() == v)
    tx = secrets.token_hex(32)
    staged = cut.stage(root, d, image, tx, cfg)
    return dict(
        version=1,
        root=str(root),
        **opts,
        generation=tx,
        scripts=scripts,
        staged=staged,
        receipt=rec,
        binding=b,
        assembly=core.read_private(host / "assembly.json"),
        admitted=core.read_private(host / "admitted-assembly.json"),
        purge=stamp,
        oom=d.inspect(old[0])["HostConfig"]["OomScoreAdj"],
    )


def park(d, name, pair):
    active = "/" + name + "-api"
    retired = "/" + name + "-before-earlink-" + pair[0][:16]
    s = d.inspect(pair[0])
    cut.need(
        [s["Id"], s["Image"]] == pair
        and s["Name"] in (active, retired)
        and not s["State"]["OOMKilled"]
        and s["State"]["Status"] in ("running", "exited")
    )
    if s["HostConfig"]["RestartPolicy"]["Name"] != "no":
        cut.need(
            s["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped" and s["Name"] == active
        )
        d("update", "--restart=no", s["Id"])
    if s["State"]["Running"]:
        cut.need(s["Name"] == active)
        d("stop", "--time=-1", s["Id"])
    s = d.inspect(pair[0])
    cut.need(
        s["HostConfig"]["RestartPolicy"]["Name"] == "no"
        and s["State"]["Status"] == "exited"
        and s["State"]["ExitCode"] in (0, 143)
        and not s["State"]["OOMKilled"]
        and not s["State"]["Running"]
    )
    if s["Name"] == active:
        d("rename", s["Id"], retired[1:])
    cut.need(d.inspect(pair[0])["Name"] == retired)


def candidate(root, d, wal):
    tx = wal["generation"]
    name = wal["receipt"]["site"]["name"]
    image = wal["api_image"]
    # A random transaction label binds even the crash window after docker create but before receipt.
    cid = d(
        "ps",
        "-aq",
        "--no-trunc",
        "--filter",
        "label=ear.migration=" + tx,
        "--filter",
        "label=ear.fresh.generation=" + name,
    )
    if not cid:
        cid = cut.create_api(d, root, name, image, wal["oom"], tx)
    cut.need(re.fullmatch("[0-9a-f]{64}", cid))
    s = d.inspect(cid)
    active = "/" + name + "-api"
    stage = active + "-earlink-" + tx[:16]
    cut.need(
        s["Id"] == cid
        and s["Image"] == image
        and s["Name"] in (active, stage)
        and s["Config"]["Labels"].get("ear.migration") == tx
        and s["Config"]["User"] == "10001:10001"
        and s["Path"] == core.PY
        and s["Args"]
        == ["-I", "-B", "-c", core.SERVE, "serve-multiuser", "--config", core.API_CONFIG]
        and s["State"]["Status"] in ("created", "running", "exited")
        and not s["State"]["OOMKilled"]
    )
    # Inspect exact bindings/environment *before* allowing a recovered candidate to execute.
    simulated = s | {"State": {"Running": True, "Health": {"Status": "healthy"}}}
    core.check_live(
        lambda *a: json.dumps([simulated]), name + "-api", cid, image, name, life.MANAGED, root
    )
    cut.need(
        not s["HostConfig"]["Devices"]
        and not s["HostConfig"]["GroupAdd"]
        and not s["HostConfig"]["PidMode"]
        and not s["HostConfig"]["PublishAllPorts"]
        and s["HostConfig"]["SecurityOpt"] == ["no-new-privileges:true"]
    )
    if s["Name"] == stage:
        cut.need(not s["State"]["Running"])
        d("rename", cid, active[1:])
    if not s["State"]["Running"]:
        d("start", cid)
    ui.healthy(d, cid)
    core.check_live(d, name + "-api", cid, image, name, life.MANAGED, root)
    cut.need(life.verify_genesis(root, d, core, cid) == tx)
    return cid


def transfer(root, d, wal):
    host = root / "host"
    tx = wal["generation"]
    name = wal["receipt"]["site"]["name"]
    image = wal["api_image"]
    park(d, name, wal["old_api"])
    cut.apply_scripts(root, wal["scripts"])
    data_ready = host / "earlink-migration-data.json"
    proof = {"generation": tx, "wal": cut.digest(cut.read(host / WAL, 0o600))}
    if os.path.lexists(data_ready):
        cut.need(core.read_private(data_ready) == proof)
        for name_, pin in wal["staged"]["dirs"].items():
            cut.need(cut.statpin(root / "private" / name_) == pin)
    else:
        cut.migrate_markers(root, d, image, wal["old_generation"], tx)
        cut.publish_dirs(root, d, wal["staged"], image)
        cut.publish(data_ready, cut.blob(proof))
    cid = candidate(root, d, wal)
    installed, binding, assembly = cut.bind_new(root, wal, cid, tx)
    life._pins(root, binding, d.inspect(cid), core)
    new_intent = wal["purge"] | {"generation": tx, "profile": life.MANAGED, "api": cid}
    for path, old, new in [
        (root / "installed.json", wal["receipt"], installed),
        (host / "binding.json", wal["binding"], binding),
        (host / "assembly.json", wal["assembly"], assembly),
        (
            host / "admitted-assembly.json",
            wal["admitted"],
            assembly | {"trusted_network_no_docker": True},
        ),
        (host / "purge-service.intent", wal["purge"], new_intent),
    ]:
        cut.publish(path, cut.blob(new), before=cut.digest(cut.blob(old)))
    oldstamp = host / "purge-service.json"
    archive = host / ("purge-before-earlink-" + wal["old_generation"] + ".json")
    if not os.path.lexists(archive):
        cut.need(core.read_private(oldstamp) == wal["purge"])
        cut.rename_new(oldstamp, archive)
    cut.need(not os.path.lexists(oldstamp) and core.read_private(archive) == wal["purge"])
    cut.verify_release(root, wal)
    # Parse/check the new binding in the same frozen host executable the account service uses.
    rel = root / "mapped-release"
    code = """import sys,json
from pathlib import Path
sys.path.insert(0,sys.argv[1]); h=Path(sys.argv[2])
from octopus_mapped_runtime import ApiView, BindingConfig
from provision_accounts import HostInventory
inv=HostInventory.model_validate(json.loads((h/'account-only.json').read_bytes())['inventory'])
b=BindingConfig.model_validate_json((h/'binding.json').read_bytes())
ApiView(inv,b,h/'assembly.json').preflight_no_network()
"""
    core.run(
        [
            rel / "rootfs/usr/bin/python3",
            "-IB",
            "-c",
            code,
            rel / "source/deploy/account-runtime",
            host,
        ]
    )
    cut.manager(root, d, installed, wal["worker_image"], tx)
    cut.need(d.inspect(wal["old_api"][0])["State"]["Running"] is False)
    d("update", "--restart=unless-stopped", cid)
    cut.need(d.inspect(cid)["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped")
    cut.publish(
        host / DONE,
        cut.blob({"generation": tx, "api": cid, "wal": cut.digest(cut.read(host / WAL, 0o600))}),
    )
    return {
        "stage": "prepared-not-admitted",
        "profile": life.MANAGED,
        "generation": tx,
        "api": cid,
        "device_enabled": False,
    }


def execute(a):
    os.umask(0o077)
    root = a.state
    host = root / "host"
    ui.private_dir(root)
    ui.private_dir(host)
    cut.need(
        os.geteuid() == os.getegid() == 1000
        and root.parent == Path.home()
        and re.fullmatch("[a-z][a-z0-9-]{1,48}", root.name)
    )
    opts = {
        "old_api": [a.old_container, a.old_image],
        "old_generation": a.old_generation,
        "old_seal_sha": a.old_seal_sha,
        "api_image": a.api_image,
        "worker_image": a.worker_image,
    }
    cut.need(
        all(
            re.fullmatch("[a-f0-9]{64}", s)
            for s in (a.old_container, a.old_generation, a.old_seal_sha)
        )
        and all(
            re.fullmatch("sha256:[a-f0-9]{64}", s)
            for s in (a.old_image, a.api_image, a.worker_image)
        )
        and len({a.old_image, a.api_image, a.worker_image}) == 3
    )
    initial = core.read_private(root / "installed.json")
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    cut.need(initial["site"]["root"] == str(root) and initial["site"]["name"] == name)
    fence(name, root)
    with ui.locks(root, initial, True):
        cut.need(initial == core.read_private(root / "installed.json"))
        fence(name, root)
        d = ui.Engine(root, initial)
        path = host / WAL
        if not os.path.lexists(path):
            cut.need(not os.path.lexists(host / DONE))
            rec = preflight(root, d, initial, opts)
            cut.publish(path, cut.blob(rec))
        wal = core.read_private(path)
        cut.need(
            wal["version"] == 1
            and wal["root"] == str(root)
            and all(wal[k] == v for k, v in opts.items())
            and wal["receipt"]["lock"] == initial["lock"]
            and wal["receipt"]["docker"] == initial["docker"]
        )
        cut.check_staged(root, wal["staged"], wal["generation"])
        if os.path.lexists(host / DONE):
            done = core.read_private(host / DONE)
            cut.need(
                done["generation"] == wal["generation"]
                and done["wal"] == cut.digest(cut.read(path, 0o600))
                and done["api"] == initial["containers"]["api"][0]
            )
            return {"stage": "already-prepared", "generation": done["generation"]}
        return transfer(root, d, wal)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--state", type=Path, required=True)
    for key in (
        "old-container",
        "old-image",
        "old-generation",
        "old-seal-sha",
        "api-image",
        "worker-image",
    ):
        p.add_argument("--" + key, required=True)
    try:
        print(json.dumps(execute(p.parse_args()), sort_keys=True))
    except (ValueError, RuntimeError, OSError, KeyError, TypeError):
        sys.exit(
            "EarLink migration refused or incomplete; keep ingress fenced and retry only the same "
            "reviewed transaction. No rollback or data reset."
        )
