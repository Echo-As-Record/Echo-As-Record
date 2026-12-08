"""Render a deterministic, secret-free admin handoff without running anything as root."""

import hashlib
import io
import json
import os
import tarfile


def payloads(repo, state, site, pg):
    name = site["name"]
    lanes = state / "host/lanes"
    ls = lanes.stat()
    exe = (state / "mapped-release/rootfs/usr/bin/python3").stat()
    selector = hashlib.sha256(
        f"{lanes}:{ls.st_dev}:{ls.st_ino}:{exe.st_dev}:{exe.st_ino}".encode()
    ).hexdigest()
    settings = {
        "state": str(state),
        "name": name,
        "selector": selector,
        "reserved_ports": sorted({pg, *site["reserved_ports"]}),
    }
    unit = f"""[Unit]
Description=Ear private Web Unix transport
[Socket]
ListenStream=/run/{name}-web.sock
SocketUser=1000
SocketGroup=1000
SocketMode=0600
RemoveOnStop=yes
[Install]
WantedBy=sockets.target
"""
    setpriv = "/usr/bin/setpriv --reuid=110000 --regid=110000 --clear-groups --no-new-privs"
    proxy = "/usr/lib/systemd/systemd-socket-proxyd"
    service = f"""[Unit]
Description=Ear private API Unix relay
Requires={name}-web.socket
After={name}-web.socket
[Service]
ExecStart={setpriv} {proxy} /run/ear-private-target/api.sock
PrivateNetwork=yes
PrivateDevices=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=tmpfs
BindReadOnlyPaths={state}/private/mapped/api-run:/run/ear-private-target
CapabilityBoundingSet=CAP_SETUID CAP_SETGID
NoNewPrivileges=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX
RestrictSUIDSGID=yes
LockPersonality=yes
UMask=0077
"""
    static = repo / "deploy/clean-install"
    return {
        "enroll.sh": (repo / "deploy/fresh-host/enroll.sh").read_bytes(),
        "enrollment_paths.py": (repo / "deploy/fresh-host/enrollment_paths.py").read_bytes(),
        "fresh-network": (static / "fresh_network.py").read_bytes(),
        "fresh-network.service": (static / "ear-fresh-network.service").read_bytes(),
        "settings.json": json.dumps(settings, sort_keys=True).encode(),
        "http.socket": unit.encode(),
        "http.service": service.encode(),
    }


def prepare(repo, state, site, pg):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, raw in sorted(payloads(repo, state, site, pg).items()):
            entry = tarfile.TarInfo(name)
            entry.size = len(raw)
            entry.mode = 0o755 if name in ("enroll.sh", "fresh-network") else 0o644
            tar.addfile(entry, io.BytesIO(raw))
    raw = data.getvalue()
    p = state / "host/enrollment.tar"
    if os.path.lexists(p):
        if p.is_symlink() or not p.is_file() or p.read_bytes() != raw:
            raise ValueError("host enrollment package drift; refusing replacement")
    else:
        with p.open("xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
    return {"package": str(p), "sha256": hashlib.sha256(raw).hexdigest(), "applied": False}
