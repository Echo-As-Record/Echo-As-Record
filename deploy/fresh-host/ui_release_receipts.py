"""Four-receipt CAS for an admitted fresh v2, restricted to its API identity.

Caller owns the durable private WAL, fenced ingress and all receipt/worker writers,
including the state-directory and original offline-execution locks. This module does
not take those locks a second time, run any containers, or establish live admission.
A crash between replacements leaves a mixture of two *exact* byte images. Recovery
uses the same protected snapshot; it must never derive a fresh baseline in place.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from lifecycle_profile import PROFILE, descriptors
from offline_execution_lock import fresh_lock_fields

_NAMES = ("installed.json", "binding.json", "purge-service.intent", "purge-service.json")
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_MAX = 1 << 20


def _need(ok):
    if not ok:
        raise ValueError("unverified API receipt transaction")


def _pin(fd):
    s = os.fstat(fd)
    return [s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode]


@contextmanager
def _dirs(root):
    root = Path(root)
    _need(root.is_absolute() and root.parent == Path.home() and root == root.resolve(strict=True))
    with ExitStack() as stack:

        def opened(path, parent=None):
            fd = os.open(path, _DIR, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        fd = opened("/")
        for part in root.parts[1:]:
            st = os.fstat(fd)
            _need(
                st.st_uid in (0, os.geteuid())
                and (not st.st_mode & 0o022 or (st.st_uid == 0 and st.st_mode & stat.S_ISVTX))
            )
            fd = opened(part, fd)
        host = opened("host", fd)
        for d in (fd, host):
            s = os.fstat(d)
            _need(
                (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) == (os.geteuid(), os.getegid(), 0o700)
            )
        yield fd, host


def _read(fd, name):
    f = os.open(name, _READ, dir_fd=fd)
    try:
        s = os.fstat(f)
        _need(
            stat.S_ISREG(s.st_mode)
            and s.st_nlink == 1
            and 0 < s.st_size <= _MAX
            and (s.st_uid, s.st_gid, stat.S_IMODE(s.st_mode)) == (os.geteuid(), os.getegid(), 0o600)
        )
        with os.fdopen(f, "rb", closefd=False) as stream:
            raw = stream.read(_MAX + 1)
        end = os.fstat(f)
        _need(
            len(raw) == s.st_size
            and (end.st_size, end.st_ctime_ns) == (s.st_size, s.st_ctime_ns)
            and os.path.samestat(s, os.stat(name, dir_fd=fd, follow_symlinks=False))
        )
        return raw
    finally:
        os.close(f)


def _object(raw):
    def unique(pairs):
        _need(len(pairs) == len(dict(pairs)))
        return dict(pairs)

    obj = json.loads(raw, object_pairs_hook=unique)
    _need(type(obj) is dict)
    return obj


def _pair(v):
    _need(
        isinstance(v, (tuple, list))
        and len(v) == 2
        and all(isinstance(x, str) for x in v)
        and re.fullmatch(r"[a-f0-9]{64}", v[0])
        and re.fullmatch(r"sha256:[a-f0-9]{64}", v[1])
    )
    return list(v)


def _targets(root, before, old, new):
    old, new = _pair(old), _pair(new)
    _need(all(a != b for a, b in zip(old, new, strict=True)))
    installed, binding, intent, stamp = [_object(raw) for raw in before]
    site = installed["site"]
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    _need(
        site["name"] == name and site["root"] == str(root) and site["lifecycle_profile"] == PROFILE
    )
    _need(set(installed["containers"]) == {"api", "pg"} and installed["containers"]["api"] == old)
    pg = _pair(installed["containers"]["pg"])
    _need(pg[0] not in (old[0], new[0]) and pg[1] not in (old[1], new[1]))
    _need(
        binding["version"] == 2
        and binding["installation_mode"] == "fresh"
        and binding["lifecycle_profile"] == PROFILE
        and [binding["api_container_id"], binding["api_image_id"]] == old
        and binding["fresh_docker"] == installed["docker"]["target"]
        and fresh_lock_fields(root / "host", binding) == installed["lock"]
    )
    generation = binding["device_never_generation"]
    _need(isinstance(generation, str) and re.fullmatch(r"[0-9a-f]{64}", generation))
    units = {
        u: hashlib.sha256(text.encode()).hexdigest() for u, text in descriptors(root, name).items()
    }
    _need(
        intent
        == stamp
        == dict(version=1, profile=PROFILE, generation=generation, api=old[0], units=units)
    )
    installed["containers"]["api"] = new
    binding.update(api_container_id=new[0], api_image_id=new[1])
    intent["api"] = stamp["api"] = new[0]
    return [
        json.dumps(obj, sort_keys=True, allow_nan=False).encode()
        for obj in (installed, binding, intent, stamp)
    ]


def snapshot(root, old, new):
    """Return a JSON-safe WAL payload; persist and fsync it before the first apply."""
    root = Path(root)
    with _dirs(root) as (rd, hd):
        before = [_read(rd if i == 0 else hd, n) for i, n in enumerate(_NAMES)]
        after = _targets(root, before, old, new)
        return dict(
            version=1,
            root=str(root),
            dirs=[_pin(rd), _pin(hd)],
            old=_pair(old),
            new=_pair(new),
            files={
                n: [base64.b64encode(v).decode("ascii") for v in (a, b)]
                for n, a, b in zip(_NAMES, before, after, strict=True)
            },
        )


def _replace(fd, name, was, target):
    # Unique staging name: do not adopt/delete someone else's leftover after a crash.
    tmp = ".ui-receipt-" + secrets.token_hex(16)
    f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(f, "wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(target)
            out.flush()
            os.fsync(out.fileno())
        _need(_read(fd, name) == was and _read(fd, tmp) == target)
        os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=fd)
    os.fsync(fd)


def apply(root, snap, forward=True):
    """Idempotently install (or restore) only approved pre/post bytes under the caller's fence."""
    root = Path(root)
    _need(
        type(forward) is bool
        and type(snap) is dict
        and snap.get("version") == 1
        and set(snap) == {"version", "root", "dirs", "old", "new", "files"}
        and snap["root"] == str(root)
        and set(snap["files"]) == set(_NAMES)
    )
    with _dirs(root) as (rd, hd):
        _need(snap["dirs"] == [_pin(rd), _pin(hd)])
        before, after = [], []
        for name in _NAMES:
            pair = snap["files"][name]
            _need(type(pair) is list and len(pair) == 2)
            for value, dest in zip(pair, (before, after), strict=True):
                _need(isinstance(value, str) and len(value) <= 4 * ((_MAX + 2) // 3))
                raw = base64.b64decode(value, validate=True)
                _need(0 < len(raw) <= _MAX)
                dest.append(raw)
        # Do not trust a WAL's target payload or permit it to edit unrelated fields.
        _need(after == _targets(root, before, snap["old"], snap["new"]))
        rows = [
            (rd if i == 0 else hd, n, a, b)
            for i, (n, a, b) in enumerate(zip(_NAMES, before, after, strict=True))
        ]
        for fd, n, a, b in rows:
            _need(_read(fd, n) in (a, b))  # reject ANY third state before ANY new writes
        for fd, n, a, b in rows:
            was = _read(fd, n)
            _need(was in (a, b))
            target = b if forward else a
            if was != target:
                _replace(fd, n, was, target)
        # A previous process may have been interrupted immediately following rename.
        os.fsync(hd)
        os.fsync(rd)
        for fd, n, a, b in rows:
            _need(_read(fd, n) == (b if forward else a))
        _need(
            os.path.samestat(os.fstat(rd), root.stat(follow_symlinks=False))
            and os.path.samestat(os.fstat(hd), os.stat("host", dir_fd=rd, follow_symlinks=False))
        )
