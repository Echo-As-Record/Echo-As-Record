"""Assert dependency boundaries in a fresh interpreter, not machine-specific timings."""

import subprocess
import sys
from pathlib import Path

import pytest

HELPERS = Path(__file__).resolve().parents[1] / "deploy/account-runtime"


@pytest.mark.parametrize(
    ("statement", "unneeded"),
    [
        ("from ear_api.multiuser import MultiuserSettings", ("ear_api.app", "ear_storage.http")),
        ("import mapped_lane_layout", ("ear_api.app", "ear_api.multiuser", "ear_adapter.runtime")),
        (
            "import octopus_mapped_worker",
            ("tools.mvp_worker", "ear_api.app", "ear_adapter.runtime"),
        ),
        (
            "import octopus_mapped_services; from ear_llm_gateway import Gateway, create_app",
            ("ear_storage.http", "provision_local", "psycopg"),
        ),
    ],
)
def test_import_only_requested_role(statement, unneeded):
    code = (
        f"import sys; sys.path.insert(0, {str(HELPERS)!r}); {statement}; "
        f"assert not (set(sys.modules) & set({unneeded!r})), set(sys.modules) & set({unneeded!r})"
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", code], check=True, timeout=15)


@pytest.mark.parametrize("package", ["ear_adapter", "ear_extraction", "ear_llm_gateway"])
def test_lazy_exports_remain_real_objects_from_defining_package(package):
    code = f"""
from importlib import import_module
api = import_module({package!r})
assert set(api.__all__) <= set(dir(api))
for name in api.__all__:
    value = getattr(api, name)
    if name == 'ADAPTER_VERSION':
        assert value == import_module('ear_adapter.config').ADAPTER_VERSION
    else:
        assert getattr(import_module(value.__module__), value.__name__) is value
namespace = {{}}
exec('from {package} import *', namespace)
assert all(namespace[name] is getattr(api, name) for name in api.__all__)
assert not hasattr(api, 'not_a_public_symbol')
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", code], check=True, timeout=15)
