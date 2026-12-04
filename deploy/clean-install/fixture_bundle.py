"""Build a NEW sealed derivative; never edit the builder's sealed base/rootfs.
Only explicitly supplied public CA and static hosts enter the derivative. No keys.
The parent manifest is verified before and after copy; all transformations are hashed.
"""

import hashlib
import ipaddress
import json
import os
import shutil
import ssl
import stat
from pathlib import Path


def sha(data):
    return hashlib.sha256(data).hexdigest()


def inputs(ca, hosts):
    cert, names = ca.read_bytes(), hosts.read_bytes()
    if b"PRIVATE KEY" in cert or cert.count(b"-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("one public fixture CA required")
    ssl.create_default_context(cadata=cert.decode("ascii"))
    rows = [line.split() for line in names.decode("ascii").splitlines() if line.strip()]
    if ["127.0.0.1", "synthetic.invalid"] not in rows:
        raise ValueError("exact fixture host required")
    for row in rows:
        if len(row) != 2 or row[1] not in {"synthetic.invalid", "newapi.server.aytony.cn"}:
            raise ValueError("unapproved hosts entry")
        address = ipaddress.ip_address(row[0])
        if row[1] == "synthetic.invalid" and row[0] != "127.0.0.1":
            raise ValueError("fixture must be exact IPv4 loopback")
        if row[1] != "synthetic.invalid" and (
            address.is_loopback
            or address.is_unspecified
            or address.is_link_local
            or address.is_multicast
        ):
            raise ValueError("invalid upstream address")
    if len({tuple(r) for r in rows}) != len(rows):
        raise ValueError("duplicate static host")
    return cert, names


def verify(root, manifest):
    actual = {str(p.relative_to(root)) for p in root.rglob("*") if not p.is_dir()}
    if actual != set(manifest["files"]):
        raise ValueError("base file set mismatch")
    for name, record in manifest["files"].items():
        p = root / name
        if "link" in record:
            assert p.is_symlink() and os.readlink(p) == record["link"]
        else:
            assert not p.is_symlink() and p.stat().st_size == record["size"]
            assert sha(p.read_bytes()) == record["sha256"]
            assert stat.S_IMODE(p.stat().st_mode) == record["mode"]


def build(base: Path, output: Path, ca: Path, hosts: Path):
    assert not output.exists() and not output.with_name(output.name + ".manifest.json").exists()
    cert, names = inputs(ca, hosts)
    parent_path = base.with_name(base.name + ".manifest.json")
    parent = json.loads(parent_path.read_text())
    verify(base, parent)
    # A separate, not-yet-sealed output tree. No changes to the immutable parent.
    shutil.copytree(base, output, symlinks=True)
    for p in [output, *[x for x in output.rglob("*") if x.is_dir()]]:
        p.chmod(0o755)
    bundles = list(output.glob("usr/lib/python*/site-packages/certifi/cacert.pem"))
    assert len(bundles) == 1
    bundle = bundles[0]
    original = bundle.read_bytes()
    bundle.chmod(0o644)
    bundle.write_bytes(original.rstrip() + b"\n" + cert)
    (output / "etc/hosts").write_bytes(names)
    (output / "etc/resolv.conf").write_text(
        "nameserver 192.168.1.1\noptions timeout:2 attempts:1\n"
    )
    (output / "etc/nsswitch.conf").write_text("hosts: files dns\n")
    files = {}
    for p in sorted(output.rglob("*")):
        name = str(p.relative_to(output))
        if p.is_symlink():
            files[name] = {"link": os.readlink(p)}
        elif p.is_dir():
            p.chmod(0o555)
        else:
            assert stat.S_ISREG(p.stat().st_mode)
            p.chmod(0o555 if p.stat().st_mode & 0o111 else 0o444)
            files[name] = {
                "sha256": sha(p.read_bytes()),
                "size": p.stat().st_size,
                "mode": stat.S_IMODE(p.stat().st_mode),
            }
    output.chmod(0o755)
    result = parent | {
        "files": files,
        "bytes": sum(x.get("size", 0) for x in files.values()),
        "derivative": {
            "parent_manifest_sha256": sha(parent_path.read_bytes()),
            "fixture_ca_sha256": sha(cert),
            "static_hosts_sha256": sha(names),
            "original_certifi_sha256": sha(original),
            "certifi_path": str(bundle.relative_to(output)),
            "fixture_scope": (
                "third fixture only; no owner/provider credentials; remove in production artifact"
            ),
        },
    }
    target = output.with_name(output.name + ".manifest.json")
    target.write_text(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    target.chmod(0o444)
    verify(base, parent)
    verify(output, result)
    return {
        "bytes": result["bytes"],
        "files": len(files),
        "source_sha256": result["source_sha256"],
        "derivative": result["derivative"],
    }
