"""Opt-in kernel proof for the vm-remote/Octopus mapping, no daemon or network.

Run with EAR_C32_TEST_UID_MAP=1 as host UID/GID 1000 with subordinate ranges
100000:65536 (both IDs). Owns only fresh /tmp fixtures. Never targets live data.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("EAR_C32_TEST_UID_MAP") != "1",
    reason="opt-in local kernel proof with disposable roots and vm-remote UID/GID mapping",
)

_UNSHARE = (
    "/usr/bin/unshare",
    "--user",
    "--map-users",
    "0:1000:1",
    "--map-users",
    "1:100000:65536",
    "--map-groups",
    "0:1000:1",
    "--map-groups",
    "1:100000:65536",
    "--mount",
    "--propagation",
    "private",
    "--",
)
_SETUP = r"""
set -eu
base=$1 stage=$2 role=$3
umask 077
if [ "$role" = setup ]; then
    for name in directory spool profile gateway other; do
        mkdir -- "$base/$name"
        chown 10001:10001 -- "$base/$name"
    done
    exit 0
fi
mount -t tmpfs -o mode=0711,nosuid,nodev,noexec,size=1m none "$stage"
for name in directory spool profile; do
    mkdir -- "$stage/$name"
    mount --bind "$base/$name" "$stage/$name"
done
if [ "$role" != api ]; then
    mount -o remount,bind,ro,nosuid,nodev,noexec "$stage/directory"
    mount -o remount,bind,ro,nosuid,nodev,noexec "$stage/profile"
    mkdir -- "$stage/gateway"
    mount --bind "$base/gateway" "$stage/gateway"
fi
exec /usr/bin/setpriv --reuid 10001 --regid 10001 --clear-groups --no-new-privs \
     --bounding-set=-all --inh-caps=-all --ambient-caps=-all -- \
     /usr/bin/python3 -I -B -c "$4" "$base" "$stage" "$role"
"""

# This is explicitly a kernel/DAC + WAL + rename/flock probe, not an Ear or
# Docker daemon substitute. Two independent user/mount namespaces view the
# same exact inodes. Stdlib only, no secret or uploaded media.
_CLIENT = r"""
import fcntl, json, os, sqlite3, stat, sys
from pathlib import Path
base, path = map(Path, sys.argv[1:3])
role = sys.argv[3]
assert os.getresuid() == (10001,) * 3 and os.getresgid() == (10001,) * 3
assert not os.getgroups()
fields = dict(l.rstrip().split(':', 1) for l in open('/proc/self/status'))
assert int(fields['NoNewPrivs']) == 1
assert all(int(fields[k], 16) == 0 for k in ('CapEff', 'CapPrm', 'CapBnd', 'CapAmb', 'CapInh'))
for hidden in (base / 'other', base / 'spool', Path('/run/user/1000')):
    assert not os.access(hidden, os.X_OK)
assert not os.path.lexists(path / 'other')
assert not os.access('/var/run/docker.sock', os.W_OK)  # Do not connect to any daemon.
for name in ('directory', 'spool', 'profile'):
    info = (path / name).stat()
    assert stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == 10001
if role == 'api':
    assert not (path / 'gateway').exists()
else:
    assert os.statvfs(path / 'profile').f_flag & os.ST_RDONLY
    assert os.statvfs(path / 'directory').f_flag & os.ST_RDONLY

profile = path / 'profile/profile.json'
spool = path / 'spool/intake.sqlite3'
fd = os.open(path / 'directory', os.O_RDONLY | os.O_DIRECTORY)

def replace(revision):
    tmp = profile.with_suffix('.tmp')
    tmp.write_text(json.dumps({'revision': revision}))
    os.replace(tmp, profile)

with sqlite3.connect(spool) as db:
    if role == 'api':
        assert db.execute('PRAGMA journal_mode=wal').fetchone() == ('wal',)
        db.execute('CREATE TABLE spool (id INTEGER PRIMARY KEY)')
        db.execute('INSERT INTO spool VALUES (1)')
        db.commit()
        for file in (spool, Path(str(spool) + '-wal'), Path(str(spool) + '-shm')):
            info = file.stat()
            assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == 10001
        replace(1)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print('ready', flush=True)
        assert input() == 'replace'
        replace(2)
        fcntl.flock(fd, fcntl.LOCK_UN)
        assert input() == 'finish'
        assert db.execute('SELECT id FROM spool ORDER BY id').fetchall() == [(1,), (2,)]
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('split namespace did not share lifecycle flock')
        before = profile.stat()
        assert stat.S_IMODE(before.st_mode) == 0o600
        assert json.loads(profile.read_text()) == {'revision': 1}
        assert db.execute('SELECT id FROM spool').fetchall() == [(1,)]
        db.execute('INSERT INTO spool VALUES (2)')
        db.commit()
        journal = path / 'gateway/journal.sqlite3'
        with sqlite3.connect(journal) as state:
            state.execute('CREATE TABLE status (id INTEGER PRIMARY KEY)')
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        print('ready', flush=True)
        assert input() == 'check'
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert profile.stat().st_ino != before.st_ino
        assert json.loads(profile.read_text()) == {'revision': 2}
print(json.dumps({n: (path / n).stat().st_ino for n in ('directory', 'spool', 'profile')}))
"""


def test_exact_roots_share_wal_rename_and_flock_without_host_access():
    assert os.geteuid() == os.getegid() == 1000
    with (
        tempfile.TemporaryDirectory(prefix="ear-c32-fixture-", dir="/tmp") as base,
        tempfile.TemporaryDirectory(prefix="ear-c32-api-", dir="/tmp") as api_stage,
        tempfile.TemporaryDirectory(prefix="ear-c32-worker-", dir="/tmp") as worker_stage,
    ):

        def command(stage, role):
            return (*_UNSHARE, "/usr/bin/sh", "-c", _SETUP, "proof", base, stage, role, _CLIENT)

        subprocess.run(command(api_stage, "setup"), env={}, timeout=10, check=True)
        for name in ("directory", "spool", "profile", "gateway", "other"):
            info = (Path(base) / name).lstat()
            assert (info.st_uid, info.st_gid, info.st_mode & 0o777) == (110000, 110000, 0o700)
            with pytest.raises(PermissionError):
                list((Path(base) / name).iterdir())

        def start(stage, role):
            return subprocess.Popen(
                command(stage, role),
                env={},
                text=True,
                cwd="/",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        def ready(proc):
            import select

            assert proc.stdout is not None
            assert select.select([proc.stdout], [], [], 10)[0], "proof child did not start"
            if proc.stdout.readline() != "ready\n":
                _, err = proc.communicate(timeout=10)
                pytest.fail(err)

        def send(proc, line):
            assert proc.stdin is not None
            proc.stdin.write(line + "\n")
            proc.stdin.flush()

        api = worker = None
        try:
            api = start(api_stage, "api")
            ready(api)
            worker = start(worker_stage, "worker")
            ready(worker)
            send(api, "replace")
            send(api, "finish")
            api_out, api_err = api.communicate(timeout=10)
            assert api.returncode == 0, api_err
            send(worker, "check")
            worker_out, worker_err = worker.communicate(timeout=10)
            assert worker.returncode == 0, worker_err
            assert json.loads(api_out) == json.loads(worker_out)
        finally:
            for proc in (api, worker):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)
            # Host UID cannot traverse the children even at teardown. The same
            # temporary namespace (with its intended capabilities) cleans them;
            # never loosen modes or reown fixtures to make cleanup succeed.
            subprocess.run(
                (*_UNSHARE, "/usr/bin/rm", "-rf", "--", *(str(p) for p in Path(base).iterdir())),
                env={},
                timeout=10,
                check=True,
            )
