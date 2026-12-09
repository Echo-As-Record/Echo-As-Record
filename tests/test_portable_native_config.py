"""Only synthetic configuration in temporary directories; no native instance is started."""

import os
import traceback
from pathlib import Path

import pytest

from deploy.portable.native.site_config import ConfigError, load


def _file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def _env(home: Path) -> dict[str, str]:
    return {"HOME": str(home)}


def test_no_file_does_not_create_state_or_inherit_unrelated_variables(tmp_path):
    home = tmp_path / "new home 测试"
    env = _env(home) | {
        "XDG_CONFIG_HOME": "",
        "XDG_RUNTIME_DIR": "/other",
        "EAR_API_EXTERNAL_HTTPS_ORIGIN": "https://wrong.example.test",
        "HTTP_PROXY": "not-for-the-child",
        "PATH": "other-path",
    }
    result = load(env, None, None, None)
    assert (result.port, result.origin) == (18186, None)
    assert (result.max_size_mb, result.keep_files, result.level) == (20, 5, "info")
    assert result.env == {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
    }
    assert not home.exists() and env["XDG_CONFIG_HOME"] == ""


def test_default_toml_sets_xdg_roots_not_application_subdirectories(tmp_path):
    site = _file(
        tmp_path / ".config/ear-portable/config.toml",
        f'''[server]
port = 65535
external_origin = "https://ear.example.test"
[paths]
config = "~/settings"
data = "{tmp_path}/data root"
state = "~/state"
[logging]
level = "warning"
max_size_mb = 1024
keep_files = 100
''',
    )
    site.chmod(0o400)
    settings = load(_env(tmp_path), None, None, None)
    assert (settings.port, settings.origin) == (65535, "https://ear.example.test")
    assert (settings.max_size_mb, settings.keep_files, settings.level) == (1024, 100, "warning")
    assert settings.env == {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "settings"),
        "XDG_DATA_HOME": str(tmp_path / "data root"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
    }
    assert not (tmp_path / "settings").exists()
    assert "ear.example.test" not in repr(settings) and str(tmp_path) not in repr(settings)


def test_file_discovery_and_overrides_are_independent(tmp_path):
    env = _env(tmp_path) | {
        "XDG_CONFIG_HOME": str(tmp_path / "site"),
        "XDG_DATA_HOME": str(tmp_path / "env-data"),
        "XDG_STATE_HOME": str(tmp_path / "env-state"),
        "EAR_PORT": "18200",
        "EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN": "https://env.example.test",
    }
    _file(
        tmp_path / "site/ear-portable/config.toml",
        """[server]
port = 18000
external_origin = "https://file.example.test"
[paths]
config = "~/file-config"
data = "~/file-data"
state = "~/file-state"
[logging]
level = "error"
max_size_mb = 1
keep_files = 1
""",
    )
    result = load(env, None, None, None)
    assert result.env == {k: v for k, v in env.items() if not k.startswith("EAR_")}
    assert (result.port, result.origin) == (18200, "https://env.example.test")
    assert (result.max_size_mb, result.keep_files, result.level) == (1, 1, "error")
    cli = load(env, None, 1, "https://cli.example.test")
    assert (cli.port, cli.origin) == (1, "https://cli.example.test")
    assert load(env, None, None, "").origin is None
    env["EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN"] = ""
    assert load(env, None, None, None).origin is None
    explicit = _file(tmp_path / "private.toml", '[server]\nexternal_origin = ""')
    assert load(env, explicit, None, None).level == "info"
    with pytest.raises(ConfigError):
        load(env, tmp_path / "missing.toml", None, None)


@pytest.mark.parametrize(
    "text",
    [
        "[private-key]",
        "server = 3",
        "[[paths]]",
        "server.extra = 1",
        "paths.extra = 1",
        "logging.extra = 1",
        "server.port = true",
        "server.port = 0",
        "server.port = 65536",
        'server.port = "18186"',
        "server.external_origin = 42",
        "paths.config = false",
        'paths.data = "relative"',
        'paths.state = "/a/../b"',
        'paths.state = "~someone/state"',
        'paths.data = "/"',
        'paths.config = "~/a\\nb"',
        "logging.max_size_mb = 0",
        "logging.max_size_mb = 1025",
        "logging.max_size_mb = 0.5",
        "logging.keep_files = 0",
        "logging.keep_files = 101",
        "logging.keep_files = false",
        'logging.level = "debug"',
        "[server]\n[server]",
        "#" * (64 * 1024 + 1),
        "paths.data = " + "[" * 2000,
    ],
    ids=lambda text: text[:32],
)
def test_reject_bad_toml_and_values(tmp_path, text):
    with pytest.raises(ConfigError):
        load(_env(tmp_path), _file(tmp_path / "site.toml", text), None, None)


@pytest.mark.parametrize("port", ["0", "65536", "1.0", "+123", "12_34", " 1", "", "１２"])
def test_strict_environment_port(tmp_path, port):
    with pytest.raises(ConfigError):
        load(_env(tmp_path) | {"EAR_PORT": port}, None, None, None)


@pytest.mark.parametrize("port", [False, 0, 65536, -1])
def test_strict_cli_port(tmp_path, port):
    with pytest.raises(ConfigError):
        load(_env(tmp_path), None, port, None)


@pytest.mark.parametrize("mode", [0o644, 0o660, 0o700, 0o200, 0o4600])
def test_reject_non_private_or_non_data_modes(tmp_path, mode):
    path = _file(tmp_path / "site.toml", "")
    path.chmod(mode)
    with pytest.raises(ConfigError):
        load(_env(tmp_path), path, None, None)


def test_reject_aliases_fifo_and_directory_even_for_optional_lookup(tmp_path):
    env = _env(tmp_path)
    original = _file(tmp_path / "real.toml", "")
    link = tmp_path / ".config/ear-portable/config.toml"
    link.parent.mkdir(parents=True, mode=0o700)
    link.symlink_to(original)
    with pytest.raises(ConfigError):
        load(env, None, None, None)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "absent")
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo, mode=0o600)
    alias = tmp_path / "alias"
    alias.hardlink_to(original)
    for config in (link, dangling, fifo, alias, original, tmp_path, Path("relative.toml")):
        with pytest.raises(ConfigError):
            load(env, config, None, None)


def test_reject_untrusted_ancestors_for_file_and_xdg_paths(tmp_path):
    target = tmp_path / "target"
    site = _file(target / "site.toml", "")
    link = tmp_path / "redirect"
    link.symlink_to(target, target_is_directory=True)
    target.chmod(0o775)
    for unsafe in (link, target):
        with pytest.raises(ConfigError):
            load(_env(tmp_path), unsafe / site.name, None, None)
        with pytest.raises(ConfigError):
            load(_env(tmp_path) | {"XDG_CONFIG_HOME": str(unsafe)}, None, None, None)
        with pytest.raises(ConfigError):
            load(_env(tmp_path) | {"XDG_STATE_HOME": str(unsafe / "new")}, None, None, None)
        file = _file(tmp_path / "outer.toml", f'paths.data = "{unsafe}/new"')
        with pytest.raises(ConfigError):
            load(_env(tmp_path), file, None, None)
    assert not (target / "new").exists()


def test_errors_do_not_show_supplied_text_or_paths(tmp_path):
    env = _env(tmp_path)
    secret = "synthetic-do-not-print"
    path = tmp_path / secret
    for payload in (None, b"\xff", f'{secret} = "{secret}"'.encode(), f'"{secret}'.encode()):
        if payload is not None:
            path.write_bytes(payload)
            path.chmod(0o600)
        with pytest.raises(ConfigError) as captured:
            load(env, path, None, None)
        assert secret not in "".join(traceback.format_exception(captured.value))
