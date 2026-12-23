"""Linux decoder launcher. Set process limits before exec, never from a threaded preexec_fn."""

import os
import resource
import sys

if __name__ == "__main__":
    for kind, limit in (
        (resource.RLIMIT_AS, 512 << 20),
        (resource.RLIMIT_CPU, 25),
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_NOFILE, 32),
    ):
        _, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(kind, (limit, limit))
    os.execve(sys.argv[1], sys.argv[1:], {})
