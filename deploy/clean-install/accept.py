#!/usr/bin/env python3
"""Single bounded private acceptance; never calls recognition/provider or cuts over."""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path("/home/aytony/ear-c32-clean")
DOCKER = [
    "/home/aytony/.local/state/ear-octopus-parallel/bin/docker",
    "--config",
    "/proc/self/fd",
    "--host",
    "unix:///run/user/1000/docker.sock",
]


def main():
    os.umask(0o077)
    prepared = json.loads((ROOT / "receipt/prepared.json").read_text())
    release = Path(prepared["release"])
    sys.path.insert(0, str(release / "source/deploy/account-runtime"))
    import psycopg
    from octopus_mapped_runtime import ApiView, BindingConfig
    from provision_accounts import HostConfig, read_document

    result = {"source_sha256": prepared["source_sha256"], "iteration": 1}
    cfg = HostConfig.model_validate(read_document(ROOT / "host/inventory.json"))
    with psycopg.connect(
        cfg.inventory.postgres_admin_dsn.get_secret_value(), connect_timeout=4
    ) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"
        ).fetchall()
        result["initial_databases"] = [r[0] for r in rows]
        assert result["initial_databases"] == ["postgres"]
        result["postgres_server_version"] = conn.info.server_version
    image_info = json.loads(
        subprocess.check_output([*DOCKER, "inspect", "--format", "{{json .}}", prepared["api"]])
    )
    assert image_info["HostConfig"]["NetworkMode"] == "none"
    assert not image_info["HostConfig"]["PortBindings"]
    assert image_info["State"]["Running"]
    result["api_no_network_or_ports"] = True
    credential = ROOT / "receipt/owner-credential.json"
    subprocess.run(
        [
            "sudo",
            "-n",
            "install",
            "-o",
            "1000",
            "-g",
            "1000",
            "-m",
            "600",
            ROOT / "mapped/bootstrap/owner.json",
            credential,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    code = r"""
import json,sys,os
from pathlib import Path
import httpx
os.umask(0o077)
a=json.load(sys.stdin)
with httpx.Client(
    transport=httpx.HTTPTransport(uds='/ear-c32/api-run/api.sock'),
    base_url='http://127.0.0.1:18186',trust_env=False,
) as c:
    assert c.get('/health/live').status_code==200
    assert c.get('/v1/me').status_code==401
    headers={'Authorization':'Bearer '+a['credential'],'Origin':'http://127.0.0.1:18186','Content-Type':'application/json'}
    me=c.get('/v1/me',headers=headers)
    assert me.status_code==200 and me.json()=={'subject':'owner','role':'admin'}
    created=c.post('/v1/settings/accounts',headers=headers,json={'subject':'cleancheck'})
    assert created.status_code==201
    issued=created.json()
    p=Path('/ear-c32/api-run/cleancheck-credential.json');p.write_text(json.dumps(issued));p.chmod(0o600)
    headers['Authorization']='Bearer '+issued['credential']
    pending=c.post('/v1/settings/account-runtime',headers=headers,json={})
    assert pending.status_code==202 and pending.json()=={'state':'pending'}
    assert c.get('/v1/settings/accounts',headers=headers).status_code==403
    print(json.dumps({'api_health':True,'unauthenticated_rejected':True,'owner_manages_with_own_credential':True,'new_user_created_via_http':True,'new_user_initialization':'pending','ordinary_user_cannot_manage':True}))
"""
    proc = subprocess.run(
        [
            *DOCKER,
            "exec",
            "-i",
            "--user",
            "10001:10001",
            prepared["api"],
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            code,
        ],
        input=credential.read_bytes(),
        capture_output=True,
    )
    (ROOT / "receipt/http.stderr").write_bytes(proc.stderr)
    assert proc.returncode == 0, "private API acceptance failed; see receipt/http.stderr"
    result.update(json.loads(proc.stdout))
    try:
        binding = BindingConfig.model_validate(read_document(ROOT / "host/binding.json"))
        view = ApiView(cfg.inventory, binding, ROOT / "host/assembly.json")
        view()
        assert view.static_subjects == frozenset()
        result["api_view"] = "verified-zero-static"
    except Exception as exc:
        result["api_view"] = "blocked"
        result["api_view_exception"] = str(exc)
    # Do not pretend the operator network assertion is enforcement. No mapped
    # runtime starts until the release has a verified OS policy and GPU handoff.
    result["runtime_started"] = False
    result["runtime_blockers"] = [
        "No clean-scoped OS egress/Docker-TCP policy has been installed or verified.",
        (
            "Current mapped backend hardcodes production native "
            "decode/recognize socket binds; synthetic isolated services are "
            "not wired."
        ),
        (
            "Current runtime SmokeLock references the production "
            "fresh/.offline-gpu-smoke.lock; GPU/lock handoff belongs to "
            "mainline."
        ),
    ]
    result["recording_upload_notes"] = "not-attempted-runtime-not-started"
    path = ROOT / "receipt/acceptance.json"
    path.write_text(json.dumps(result, indent=2) + "\n")
    path.chmod(0o600)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
