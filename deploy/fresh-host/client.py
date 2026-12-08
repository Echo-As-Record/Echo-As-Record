"""Select a canonical operator-installed Docker binary, then use a generation-private copy."""

import hashlib
import os
import shutil
import socket
import stat
from pathlib import Path


def trusted_source(command):
    selected = shutil.which(command)
    if not selected:
        raise ValueError("Docker CLI not found")
    source = Path(selected)
    if source != source.resolve(strict=True):
        raise ValueError("select the canonical Docker CLI, not a symlink")
    for p in reversed(source.parents):
        st = p.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, os.getuid()) or st.st_mode & 0o022:
            raise ValueError("Docker CLI has an untrusted path component")
    st = source.lstat()
    if not (
        stat.S_ISREG(st.st_mode)
        and st.st_uid == st.st_gid
        and st.st_uid in (0, os.getuid())
        and st.st_nlink == 1
        and stat.S_IMODE(st.st_mode) in (0o755, 0o700)
    ):
        raise ValueError("untrusted Docker CLI binary")
    return source


def target(host, command, sock, expected):
    from fresh_docker_target import capture_fresh_docker

    source = trusted_source(command)
    where = host / "docker-client"
    local = where / "docker"
    if expected is None:
        where.mkdir(mode=0o700)
        with source.open("rb") as src, local.open("xb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        local.chmod(0o700)
    fields = capture_fresh_docker(local, sock, socket.gethostname())
    with source.open("rb") as src, local.open("rb") as dst:
        h = hashlib.file_digest(dst, "sha256").hexdigest()
        if h != hashlib.file_digest(src, "sha256").hexdigest():
            raise ValueError("Docker client content drift")
    row = {"target": fields, "binary_sha256": h}
    if expected is not None and row != expected:
        raise ValueError("Docker target drift: no automatic repin")
    return local, row
