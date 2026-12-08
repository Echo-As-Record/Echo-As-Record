"""Read-only release probe for the sealed, non-standby account-purge-v1 profile.

The caller fences every ingress/writer and holds the installation and execution locks.
Never take a shared lock on the state root (not even through database_cluster()).
Only aggregate public counts and digests leave the probe. No signup, initialization,
reconciliation, purge, secret printout, SQL write or slot repair is a health check.
"""

import hashlib
import inspect
import json
import os
import re
from pathlib import Path

from lifecycle_profile import PROFILE, _pins, device_free_site, verify_genesis
from offline_execution_lock import fresh_lock_fields


def _need(ok):
    if not ok:
        raise ValueError("fresh UI release probe not proven")


def _digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _project(rows, runtime):
    subjects, lanes, retired = {}, [], set()
    for row in rows:
        name = row["subject"]
        _need(
            re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name)
            and name not in subjects
            and type(row["revision"]) is int
            and row["revision"] > 0
            and row["role"] in {"admin", "user"}
            and row["state"] in {"active", "disabled", "removed"}
            and row.get("purge_state") in {None, "completed"}
        )
        if row.get("purge_state") == "completed":
            _need(row["state"] == "removed")
            retired.add(name)
        subjects[name] = row
    _need(subjects["owner"]["state"] == "active" and subjects["owner"]["role"] == "admin")
    _need(len(runtime) == len(subjects) and {r[0] for r in runtime} == set(subjects))
    for name, state, init in runtime:
        _need(subjects[name]["state"] == state)
        # An already-completed erasure may retain its old init flag. No transfer of
        # a blocked or pending live identity or a legacy unfinished removal.
        if name not in retired:
            _need(init in {"ready", "uninitialized"})
            if init == "ready":
                lanes.append(name)
    return dict(
        accounts=len(rows),
        accounts_digest=_digest([subjects[n] for n in sorted(subjects)]),
        runtime_digest=_digest(sorted(runtime)),
        lanes=len(lanes),
        lanes_digest=_digest(sorted(lanes)),
        completed=len(retired),
        completed_digest=_digest(sorted(retired)),
    )


def _http(asset):
    import ear_api
    import httpx
    from ear_api.account_directory import AccountDirectory

    _need(
        hashlib.sha256(
            (Path(ear_api.__file__).parent / "static/results-settings.js").read_bytes()
        ).hexdigest()
        == asset
    )
    directory = AccountDirectory(Path("/ear-c32/directory/accounts.json"))
    _need(not directory.slot_bindings() and directory.standby_slot() is None)
    owner = json.loads(Path("/bootstrap/owner.json").read_bytes())
    _need(owner["subject"] == "owner" and re.fullmatch(r"[A-Za-z0-9_-]{43}", owner["credential"]))
    bearer = {"Authorization": "Bearer " + owner["credential"]}
    with httpx.Client(
        transport=httpx.HTTPTransport(uds="/api/api.sock"),
        base_url="http://127.0.0.1:18186",
        trust_env=False,
        timeout=10,
    ) as client:
        _need(client.get("/v1/me").status_code == 401)
        me = client.get("/v1/me", headers=bearer)
        _need(me.status_code == 200 and me.json() == {"subject": "owner", "role": "admin"})
        resp = client.get("/v1/settings/accounts", headers=bearer)
        _need(resp.status_code == 200 and resp.json()["purge_enabled"] is True)
        js = client.get("/results/results-settings.js")
        _need(
            js.status_code == 200
            and js.headers["content-type"].split(";")[0]
            in {"application/javascript", "text/javascript"}
            and js.headers["cache-control"] == "no-store"
            and js.headers["x-content-type-options"] == "nosniff"
            and hashlib.sha256(js.content).hexdigest() == asset
        )
    return _project(resp.json()["accounts"], directory.runtime_snapshot())


def _frozen(root, pair, cluster):
    import subprocess

    import provision_local as local
    import psycopg
    from ear_api.interaction_paths import require_private_settings_root
    from fresh_purge_database import FreshDatabase
    from fresh_purge_ledger import _catalog, _docker_set
    from octopus_mapped_runtime import ApiView, BindingConfig
    from provision_accounts import HostInventory, Lane, Plan, _mapped_fingerprint, read_document

    host = root / "host"
    # host and its child locks are separate from the EX-locked state root.
    b = read_document(host / "binding.json")
    b.update(api_container_id=pair[0], api_image_id=pair[1])
    b = BindingConfig.model_validate(b)
    conf = read_document(host / "account-only.json")
    _need(conf["enabled"] is True and conf["version"] == 1)
    inv = HostInventory.model_validate(conf["inventory"])
    _need(conf.get("standby_slot", False) is False and conf.get("standby_database", False) is False)
    view = ApiView(inv, b, host / "assembly.json")
    view.preflight_no_network()
    target = view.docker_target()
    slot = read_document(host / "slot/slot.json")
    _need(
        set(slot) == {"version", "last", "pending"}
        and slot["version"] == 1
        and slot["pending"] is None
    )
    control = host / "lanes"
    require_private_settings_root(control)
    fp = _mapped_fingerprint(inv, b.resource_root)
    accepted, lanes, dbs, containers, networks, unit_names = [], [], set(), set(), set(), set()
    with psycopg.connect(
        local.admin_dsn(inv),
        options="-c default_transaction_read_only=on "
        "-c statement_timeout=12000 -c search_path=pg_catalog",
    ) as conn:
        _need(
            conn.execute("SHOW transaction_read_only").fetchone() == ("on",)
            and conn.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
            == (cluster,)
        )
        for path in sorted(control.iterdir()):
            require_private_settings_root(path)
            plan = Plan.model_validate(read_document(path / "plan.json"))
            lane = Lane(plan, path)
            _need(plan.subject == path.name and plan.fingerprint == fp and plan.name not in dbs)
            lanes.append(path.name)
            dbs.add(plan.name)
            proof, role, db = FreshDatabase._inspect(conn, lane)
            _need(role and db)
            broker = read_document(path / "broker.json")
            network = read_document(path / "nats/network.json")
            _need(
                broker == read_document(path / "nats/container.json")
                and set(broker) == {"container_id"}
                and set(network) == {"network_id"}
            )
            cid = local._resource_id(broker["container_id"])
            nid = local._resource_id(network["network_id"])
            cn, nn = local._octopus_names(lane)
            props = local._inspect(cid, target=target)
            _need(props is not None and props["State"]["Running"] is True)
            local._verify_broker_container(props, inv, lane, target, broker, octopus=(cn, nn, nid))
            local._verify_octopus_network(target, lane, nn, nid, props)
            containers.add((cid, cn, plan.claim, "octopus-rootless"))
            networks.add((nid, nn, plan.claim, "octopus-rootless"))
            units = []
            for suffix in ("storage", "gateway"):
                unit = plan.name + "_" + suffix + ".service"
                unit_names.add(unit)
                res = subprocess.run(
                    [
                        "/usr/bin/systemctl",
                        "--user",
                        "show",
                        unit,
                        "-p",
                        "ActiveState,SubState,LoadState,MainPID,InvocationID",
                    ],
                    capture_output=True,
                    check=True,
                    timeout=8,
                    text=True,
                )
                fields = dict(line.split("=", 1) for line in res.stdout.splitlines())
                _need(
                    fields["LoadState"] == "loaded"
                    and fields["ActiveState"] == "active"
                    and fields["SubState"] == "running"
                    and int(fields["MainPID"]) > 1
                    and re.fullmatch(r"[a-f0-9]{32}", fields["InvocationID"])
                )
                units.append(fields)
            accepted.append((path.name, proof, cid, nid, units))
        _need(_catalog(conn) == ({n + "_owner" for n in dbs}, dbs))
    from mapped_cleanup_services import _list

    _need(_list("list-units", "unit") == unit_names)
    _need(
        _docker_set(target, "container") == containers
        and _docker_set(target, "network") == networks
        and not _docker_set(target, "volume")
    )
    journals = host / ".lanes-purge-v1"
    retired = []
    proofs = []
    if os.path.lexists(journals):
        require_private_settings_root(journals)
        for p in sorted(journals.iterdir()):
            _need(re.fullmatch("[0-9a-f]{64}\\.json", p.name))
            # Final journals can exceed read_document's small control-file budget.
            from ear_api.private_settings import PrivateSettingsFile

            doc = PrivateSettingsFile(p, 4 << 20, "purge_journal_unavailable", trusted_parents=True)
            with doc.locked(write=False) as fd:
                raw = doc.read(fd)
            _need(raw is not None)
            j = json.loads(raw)
            ticket = j["ticket"]
            name = ticket["logical"]
            _need(
                p.stem == hashlib.sha256(name.encode()).hexdigest()
                and ticket["fingerprint"] == fp
                and name == ticket["physical"]
                and name not in lanes
                and (j.get("cleared") is True or (j.get("empty") is True and j["idx"] == 2))
            )
            retired.append(name)
            proofs.append(hashlib.sha256(raw).hexdigest())
    return dict(
        lanes=len(lanes),
        lanes_digest=_digest(sorted(lanes)),
        completed=len(retired),
        completed_digest=_digest(sorted(retired)),
        resources_digest=_digest([cluster, accepted, proofs, slot]),
        databases=len(dbs),
        roles=len(dbs),
        lane_services=len(unit_names),
    )


def _script(fn, call, *, frozen=False):
    # Only these fixed, reviewed functions run; no serialized Python from state/WAL.
    prelude = "import hashlib,json,os,re,sys\nfrom pathlib import Path\n"
    if frozen:
        prelude += "sys.path.insert(0,sys.argv[1])\n"
    # Compile with original source line numbers; report *only* a number from our own
    # reviewed functions. Private exception strings, tracebacks and frame locals stay private.
    for f in (_need, _digest, _project, fn):
        lines, start = inspect.getsourcelines(f)
        source = "\n" * (start - 1) + "".join(lines)
        prelude += f"exec(compile({source!r}, 'ui_probe', 'exec'))\n"
    return (
        prelude
        + f"""try:
 print(json.dumps({call}))
except Exception as exc:
 line=0
 tb=exc.__traceback__
 while tb:
  if tb.tb_frame.f_code.co_filename=='ui_probe' and tb.tb_frame.f_code.co_name!='_need':
   line=tb.tb_lineno
  tb=tb.tb_next
 print(json.dumps({{'error_line':line}}))
"""
    )


class ProbeRefused(ValueError):
    """Only locally chosen stage names and numeric source locations are reportable."""


def _child(stage, payload):
    obj = json.loads(payload)
    if isinstance(obj, dict) and set(obj) == {"error_line"}:
        n = obj["error_line"]
        _need(type(n) is int and 0 <= n <= 99999)
        raise ProbeRefused(f"fresh UI release probe: {stage}:{n}")
    return obj


def _checked_summary(obj, counts, digests):
    _need(
        type(obj) is dict
        and set(obj) == set(counts) | set(digests)
        and all(type(obj[k]) is int and obj[k] >= 0 for k in counts)
        and all(isinstance(obj[k], str) and re.fullmatch("[a-f0-9]{64}", obj[k]) for k in digests)
    )


def live_probe(root, docker, core, pair, expected_asset, *, check_name=True):
    """Return compare-for-equality aggregates, excluding the expected API/asset identity changes.

    `pair` is the authorized current/candidate [container ID, image ID]. check_name=False
    permits a pre-commit candidate name; both identities, genesis and real IO are still checked.
    Caller must verify the candidate layer and the frozen release before invoking its code.
    """
    stage = "receipts"
    try:
        root = Path(root)
        cid, image = pair
        _need(
            type(check_name) is bool
            and re.fullmatch("[a-f0-9]{64}", cid)
            and re.fullmatch("sha256:[a-f0-9]{64}", image)
            and re.fullmatch("[a-f0-9]{64}", expected_asset)
        )
        rec = core.read_private(root / "installed.json")
        bind = core.read_private(root / "host/binding.json")
        name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        site = rec["site"]
        _need(
            root == root.resolve(strict=True)
            and root.parent == Path.home()
            and site["root"] == str(root)
            and site["name"] == name
            and device_free_site(site)
            and bind["installation_mode"] == "fresh"
            and bind["version"] == 2
            and bind["lifecycle_profile"] == PROFILE
            and bind["fresh_docker"] == rec["docker"]["target"]
            and fresh_lock_fields(root / "host", bind) == rec["lock"]
        )
        anchored = [bind["api_container_id"], bind["api_image_id"]]
        _need(rec["containers"]["api"] == anchored and (not check_name or anchored == [cid, image]))
        # Candidate probes override only the two live API IDs in memory before committing receipts.
        stage = "api-identity"
        info = json.loads(docker("inspect", "--type=container", cid))[0]
        _need(
            info["Id"] == cid
            and info["Image"] == image
            and (not check_name or info["Name"] == "/" + name + "-api")
            and info["Config"]["Labels"]["ear.fresh.generation"] == name
            and info["State"]["Health"]["Status"] == "healthy"
            and info["Path"] == bind["api_executable"] == core.PY
            and info["Args"]
            == bind["api_argv"]
            == ["-I", "-B", "-c", core.SERVE, "serve-multiuser", "--config", core.API_CONFIG]
        )
        env = info["Config"]["Env"]
        _need(
            [e for e in env if e.partition("=")[0] == "EAR_API_ACCOUNT_PURGE"]
            == ["EAR_API_ACCOUNT_PURGE=1"]
            and [e for e in env if e.partition("=")[0] == "EAR_API_LIFECYCLE_PROFILE"]
            == ["EAR_API_LIFECYCLE_PROFILE=" + PROFILE]
            and not any(e.partition("=")[0] in core._DEVICE_KEYS for e in env)
        )
        stage = "binds"
        _pins(root, bind, info, core)
        stage = "genesis"
        gen = verify_genesis(root, docker, core, cid, admitted=True)
        _need(gen == bind["device_never_generation"])
        stage = "postgres"
        pg, pg_image = rec["containers"]["pg"]
        core.check_live(docker, name + "-pg", pg, pg_image, name)
        pg_transport = core.read_private(root / "host/pg-transport.json")
        _need(pg_transport["pg"] == pg and pg_transport["version"] == 1)
        cluster = docker(
            "exec",
            pg,
            "sh",
            "-ec",
            'export PGPASSWORD="$(cat /run/pg-password)"; exec psql -w -XAt -U postgres -c "$1"',
            "sh",
            "SELECT system_identifier::text FROM pg_control_system()",
        )
        _need(re.fullmatch("[0-9]{1,20}", cluster))
        rel = root / "mapped-release"
        stage = "frozen"
        physical = _child(
            stage,
            core.run(
                [
                    rel / "rootfs/usr/bin/python3",
                    "-IB",
                    "-c",
                    _script(
                        _frozen, "_frozen(Path(sys.argv[2]),sys.argv[3:5],sys.argv[5])", frozen=True
                    ),
                    rel / "source/deploy/account-runtime",
                    root,
                    cid,
                    image,
                    cluster,
                ]
            ),
        )
        # Read owner material only inside a no-network helper from a previously verified image;
        # it has exactly three RO binds, no private business databases or credential output.
        mapped = root / "private/mapped"
        stage = "private-http"
        web = _child(
            stage,
            docker(
                "run",
                "--rm",
                "--pull=never",
                *core.BASE,
                "--user=10001:10001",
                "--entrypoint",
                core.PY,
                *core.mount(mapped / "api-run", "/api", True),
                *core.mount(mapped / "bootstrap", "/bootstrap", True),
                *core.mount(mapped / "directory", "/ear-c32/directory", True),
                image,
                "-IB",
                "-c",
                _script(_http, "_http(sys.argv[1])"),
                expected_asset,
            ),
        )
        stage = "compare-logical-physical"
        shared = ("lanes", "completed")
        sums = ("lanes_digest", "completed_digest")
        _checked_summary(web, ("accounts", *shared), ("accounts_digest", "runtime_digest", *sums))
        _checked_summary(
            physical, ("databases", "roles", "lane_services", *shared), ("resources_digest", *sums)
        )
        _need(
            all(web[k] == physical[k] for k in (*shared, *sums))
            and physical["databases"] == physical["roles"] == web["lanes"]
            and physical["lane_services"] == 2 * web["lanes"]
        )
        return web | physical
    except ProbeRefused:
        raise
    except Exception:
        # No private document, URL, account, SQL, credential, payload or helper stderr in logs.
        raise ProbeRefused(f"fresh UI release probe: {stage}") from None
