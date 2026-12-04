"""Pure preparation guards: no Docker, SSH, database, service or credentials."""

import ast
import importlib.util
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("clean_prepare", HERE / "prepare.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def test_api_is_private_nonroot_and_has_no_host_authority():
    args = m.api_argv(
        "sha256:" + "a" * 64,
        [
            ("directory", Path("/private/directory"), False),
            ("storage-sockets", Path("/private/sockets"), True),
        ],
    )
    assert "--network=none" in args
    assert "--user=10001:10001" in args
    assert "--read-only" in args
    assert "--cap-drop=ALL" in args
    assert "--security-opt=no-new-privileges:true" in args
    assert not any(x in args for x in ("--privileged", "--publish", "-p", "--pid=host"))
    mounts = [args[i + 1] for i, x in enumerate(args) if x == "--mount"]
    assert len(mounts) == 2
    assert all("docker.sock" not in x and "host/" not in x for x in mounts)
    assert mounts[-1].endswith(",readonly")
    assert "uds=" in m.API_CODE and "api-run/api.sock" in m.API_CODE
    assert "serve-multiuser" in args


def test_uses_only_clean_resource_names():
    source = ast.unparse(ast.parse((HERE / "prepare.py").read_text()))
    assert "'ear-c32-clean-api'" in source
    assert "'ear-c32-clean-postgres'" in source
    assert "'ear-c32-clean-db-net'" in source
    assert "'18286'" not in source and "'18386'" not in source
    assert "managed_accounts_only=True, accounts=[]" in source
    assert "bootstrap(subject='owner')" in source
    assert "'installation_mode'" not in source or "installation_mode='fresh'" in source


def test_preparation_never_claims_unverified_network():
    source = ast.unparse(ast.parse((HERE / "prepare.py").read_text()))
    assert "trusted_network_no_docker=False" in source
    assert "trusted_network_no_docker=True" not in source


def test_refresh_seals_before_start_and_preserves_data():
    source = ast.unparse(ast.parse((HERE / "refresh.py").read_text()))
    assert "inventory['enabled'] is False" in source
    assert "trusted_network_no_docker=False" in source
    assert source.index("replace(root / 'host/binding.json'") < source.index(
        "p.run([*p.DOCKER, 'start'"
    )
    assert source.index("replace(root / 'runtime-command.txt'") < source.index(
        "p.run([*p.DOCKER, 'start'"
    )
    assert "p.run([*p.DOCKER, 'stop', prior['api']])" in source
    assert "assert name == '/ear-c32-clean-api'" in source
    assert "ignore=shutil.ignore_patterns('__pycache__', '*.pyc')" in source
    assert "rmtree" not in source and "'rm'" not in source
    assert "replace(root / 'host/inventory.json'" not in source
