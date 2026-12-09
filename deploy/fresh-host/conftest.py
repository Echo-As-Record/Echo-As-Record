"""Fixtures for exercising the fresh-host setup helper without a host installation."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

# Run the one-shot entry point in its own interpreter: its real umask must not
# depend on (or change) pytest's mask. Only simulate the bind mount, UID mapping
# and privileged ACL write; user xattrs and permission checks are real.
_SETUP = """\
import os
import sys
from pathlib import Path
from unittest.mock import patch
import container_setup

root = Path(sys.argv.pop(1))
setxattr = os.setxattr
def user_xattr(p, k, v):
    if k != 'system.posix_acl_access':
        setxattr(p, k, v)

with (
    patch.object(container_setup, 'Path', lambda p: root if p == '/new' else Path(p)),
    patch.object(os, 'chown'), patch.object(os, 'fchown'),
    patch.object(os, 'setxattr', user_xattr),
):
    container_setup.main()
"""


@pytest.fixture(params=[0o022, 0o077], ids=["umask-022", "umask-077"])
def run_genesis(request, tmp_path):
    def run(*args):
        return subprocess.run(
            [sys.executable, "-c", _SETUP, str(tmp_path), *args],
            cwd=Path(__file__).resolve().parent,
            input=json.dumps({"server": {"external_https_origin": "https://ear.example"}}),
            capture_output=True,
            text=True,
            umask=request.param,
            timeout=30,
        )

    return run
