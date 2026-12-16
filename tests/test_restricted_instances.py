"""Synthetic profile and refusal checks; no host users, services or elevated privileges."""

import grp
import os
import pwd
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.portable.native import ear_instance, site_config
from deploy.portable.native.ear_instance import Instance

NATIVE = Path(ear_instance.__file__).parent


def test_identity_intervals_and_legacy_defaults():
    original = Instance.parse("default")
    assert (original.base, original.media) == (Path("/var/lib/ear"), Path("/run/ear-recording"))
    assert (original.user, original.device_group) == (10001, 10002)
    assert original.accounts == range(200000, 400000)
    assert original.tasks == range(400000, 500000)
    last = original
    for number in range(1, 1000):
        new = Instance.parse(f"test{number}:{number}")
        assert last.device_group < new.user < new.device_group < original.accounts.start
        assert last.tasks.stop == new.accounts.start < new.accounts.stop == new.tasks.start
        assert len(new.tasks) == 100000 and len(new.accounts) == 200000
        assert not new.reserved(last.tasks[-1]) and not last.reserved(new.user)
        last = new


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "demo",
        "default:1",
        "recording:1",
        "portable:1",
        "x:0",
        "next:01",
        "x:1000",
        "x:-1",
        "x:1\n",
        "../x:1",
        "a/b:1",
        "NEXT:1",
        "x:１",
        "a" * 17 + ":1",
    ],
)
def test_invalid_instance_spec(spec):
    with pytest.raises(ValueError):
        Instance.parse(spec)


def test_build_requires_explicit_restricted_profile(tmp_path):
    for flags in (["--instance", "next:1"], ["--restricted", "--instance", "default"]):
        result = subprocess.run(
            [
                sys.executable,
                str(NATIVE / "build.py"),
                "--without-earlink",
                "--python-archive",
                "missing",
                "--output",
                tmp_path / "out",
                "--scratch",
                tmp_path,
                *flags,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode and "requires --restricted" in result.stderr
        assert not any(tmp_path.iterdir())


def test_named_instance_requires_gap_free_identity_mapping():
    profile = Instance.parse("next:1")
    profile.check_mapping("0 0 4294967295")
    profile.check_mapping("10011 1234 2\n500000 200000 200000\n700000 400000 100000")
    for invalid in (
        "0 0 65536",
        "10011 10011 1\n500000 0 300000",
        "0 0 699999\n700000 700000 100000",
        "0 0 799999",
    ):
        with pytest.raises(RuntimeError, match="mapping"):
            profile.check_mapping(invalid)


def test_named_identity_has_one_os_owner():
    profile = Instance.parse("next:1")
    user = pwd.struct_passwd(("ear-next", "x", 10011, 10011, "", "/", "/usr/sbin/nologin"))
    groups = [grp.struct_group((str(gid), "x", gid, [])) for gid in (10011, 10012)]
    profile.check_service([user], groups)
    with pytest.raises(RuntimeError):
        Instance.parse("other:1").check_service([user], groups)
    with pytest.raises(RuntimeError):
        profile.check_service([user, user], groups)
    with pytest.raises(RuntimeError):
        profile.check_service([user], groups[:1])
    for gid in (500000, 699999, 700000, 799999):
        with pytest.raises(RuntimeError):
            profile.check_service([user], [*groups, grp.struct_group(("busy", "x", gid, []))])
    groups[0].gr_mem.append("other")
    with pytest.raises(RuntimeError):
        profile.check_service([user], groups)


def test_foreign_or_unmarked_state_is_not_adopted(tmp_path, monkeypatch):
    default, named = Instance.parse("default"), Instance.parse("next:1")
    assert named.base == Path("/var/lib/ear-next")
    assert named.media == Path("/run/ear-next")
    old = tmp_path / "old"
    old.mkdir()
    (old / "home").mkdir()
    default.bind_state(old)
    with pytest.raises(RuntimeError, match="unmarked"):
        named.bind_state(old)
    assert list(old.iterdir()) == [old / "home"]
    base = tmp_path / "new"
    base.mkdir()
    marker = base / ".ear-instance"
    original = Path.lstat

    def owned(path):
        info = original(path)
        if path != marker:
            return info
        fields = list(info)
        fields[4] = 0  # Simulate root ownership without changing the host.
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", owned)
    mask = os.umask(0o077)
    try:
        named.bind_state(base)
    finally:
        os.umask(mask)
    named.bind_state(base)
    for wrong in (default, Instance.parse("other:1"), Instance.parse("next:2")):
        with pytest.raises(RuntimeError):
            wrong.bind_state(base)
    marker.chmod(0o666)
    with pytest.raises(RuntimeError):
        named.bind_state(base)
    assert marker.read_bytes() == b"next:1\n"


def test_missing_or_linked_descriptor_does_not_fall_back(tmp_path, monkeypatch):
    monkeypatch.setattr(ear_instance, "__file__", str(tmp_path / "ear_instance.py"))
    monkeypatch.setenv("EAR_INSTANCE", "default")
    with pytest.raises(FileNotFoundError):
        ear_instance.installed()
    (tmp_path / "other").write_text("default\n")
    (tmp_path / "ear-instance.txt").symlink_to(tmp_path / "other")
    with pytest.raises(RuntimeError, match="untrusted"):
        ear_instance.installed()


def test_site_file_can_override_named_port(tmp_path):
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path)}
    assert site_config.load(env, None, None, None, default_port=18187).port == 18187
    site = tmp_path / "ear-portable/config.toml"
    site.parent.mkdir(mode=0o700)
    site.write_text("[server]\nport = 18250\n")
    site.chmod(0o600)
    assert site_config.load(env, None, None, None, default_port=18187).port == 18250
