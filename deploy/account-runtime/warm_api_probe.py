"""Private, bounded stdio transport. Reuse imports, never a proof or a config.

Only for the serial fresh scheduler: no daemon socket, user-selectable command,
credential, or writable mount. EOF closes the worker. Alarms also bound detached
exec lifetimes if a broken Docker transport stops forwarding EOF.
"""

import json
import os
import re
import secrets
import select
import subprocess
import time

_LIMIT = 16384
_TIMEOUT = 12.0

_START = r"""
import signal
signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.alarm(12)
"""
_LOOP = r"""
import re

def namespaces():
    for ns in ('mnt', 'pid', 'net', 'user'):
        if not os.path.samefile('/proc/self/ns/'+ns, '/proc/1/ns/'+ns):
            raise ValueError('API namespace mismatch')

while True:
    signal.alarm(300)
    request = sys.stdin.buffer.readline(160)  # nonce, closed selector and optional bounded cursor
    if not request:
        break
    match = re.fullmatch(rb'([0-9a-f]{32})(?: ([a-z0-9][a-z0-9_-]{0,31}'
                         rb'|!(?:pending_initializations|snapshot)'
                         rb'(?::[1-9][0-9]{0,6}\.[0-9a-f]{64})?))?\n', request)
    if not match:
        sys.exit(1)
    signal.alarm(12)
    pid = os.fork()
    if pid == 0:
        # A new address space per call: even validator/string caches never carry
        # credentials or previous config into the next check. No subprocess exec.
        signal.alarm(10)
        try:
            namespaces()
            info = probe()
            status = None
            if match[2] is not None:
                from ear_api.directory_probe import probe_status
                # Not a request path. Refuse substituted configuration BEFORE the
                # read. Re-read the full proof after reading account state as well.
                if info['directory'] != '/ear-c32/directory/accounts.json':
                    raise ValueError('unbound directory')
                if match[2].startswith(b'!'):
                    from ear_api.directory_probe import probe_listing
                    status = probe_listing(Path(info['directory']), match[2][1:].decode('ascii'))
                else:
                    status = probe_status(Path(info['directory']), match[2].decode('ascii'))
                if info != probe():
                    raise ValueError('view changed')
            namespaces()
            reply = json.dumps([match[1].decode('ascii'), [info, status]], separators=(',', ':'))
            if len(reply) + 1 > (32768 if match[2] == b'!snapshot' else 16384):
                os._exit(1)
            print(reply, flush=True)
        except BaseException:
            os._exit(1)
        os._exit(0)
    if os.waitpid(pid, 0)[1] != 0:
        sys.exit(1)
"""


def worker_script(definitions: str) -> str:
    return _START + definitions + _LOOP


class WarmProbe:
    def __init__(self):
        self._proc = None
        self._key = None

    def close(self):
        proc, self._proc, self._key = self._proc, None, None
        if proc is None:
            return
        try:
            proc.stdin.close()  # forward EOF to the read-only remote exec
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()  # only our local Docker CLI; child has its own alarm
                proc.wait()
        finally:
            proc.stdout.close()

    def query(self, generation, argv, *, subject=None, listing=None):
        # Process identity includes host PID + StartedAt; argv pins container,
        # executable, binds and config time. Never use a reply across requests.
        if subject is not None and (
            type(subject) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject)
        ):
            raise ValueError("invalid status subject")
        if listing is not None and (
            subject is not None
            or type(listing) is not str
            or not re.fullmatch(
                r"(?:snapshot|pending_initializations)(?::[1-9][0-9]{0,6}\.[0-9a-f]{64})?", listing
            )
        ):
            raise ValueError("invalid read operation")
        selector = "!" + listing if listing else subject
        limit = 32768 if listing == "snapshot" else _LIMIT
        key = (generation, tuple(argv))
        if self._proc is not None and (key != self._key or self._proc.poll() is not None):
            self.close()
        try:
            if self._proc is None:
                self._proc = subprocess.Popen(
                    argv,
                    cwd="/",
                    env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                    close_fds=True,
                    start_new_session=True,
                )
                self._key = key
            proc = self._proc
            nonce = secrets.token_hex(16)
            deadline = time.monotonic() + _TIMEOUT
            request = (nonce + (" " + selector if selector is not None else "") + "\n").encode(
                "ascii"
            )
            if proc.stdin.write(request) != len(request):
                raise ValueError("short request")
            data = bytearray()
            while not data.endswith(b"\n"):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError
                chunk = os.read(proc.stdout.fileno(), limit + 1 - len(data))
                if not chunk:
                    raise EOFError
                data.extend(chunk)
                if len(data) > limit or b"\n" in data[:-1]:
                    raise ValueError("invalid frame")
            if time.monotonic() >= deadline:
                raise TimeoutError
            result = json.loads(data)
            if type(result) is not list or len(result) != 2 or result[0] != nonce:
                raise ValueError("invalid reply")
            return result[1]
        except BaseException:
            self.close()
            raise
