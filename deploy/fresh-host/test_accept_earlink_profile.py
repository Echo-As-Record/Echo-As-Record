"""The destructive acceptance opt-in is pinned to precisely one matching proof family."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "probe", Path(__file__).with_name("accept_accounts.py")
)
assert spec and spec.loader
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.mark.parametrize(
    "fault", [None, "both", "no-worker", "old-profile", "old-id", "different", "unknown"]
)
def test_named_generation_never_loosens_fixture_scope(fault):
    profile = "account-purge-earlink-v1"
    gen = "e" * 64
    site = {"lifecycle_profile": profile, "device_exchange": True}
    binding = {"lifecycle_profile": profile, "device_purge_generation": gen}
    if fault == "both":
        binding["device_never_generation"] = gen
    elif fault == "no-worker":
        del site["device_exchange"]
    elif fault == "old-profile":
        binding["lifecycle_profile"] = "account-purge-v1"
    elif fault == "old-id":
        binding["device_never_generation"] = binding.pop("device_purge_generation")
    elif fault == "different":
        gen = "b" * 64
    elif fault == "unknown":
        binding["lifecycle_profile"] = site["lifecycle_profile"] = "future-profile"
    if fault is None:
        probe.require_lifecycle(site, binding, gen)
    else:
        with pytest.raises(probe.Refused, match="wrong lifecycle generation"):
            probe.require_lifecycle(site, binding, gen)
