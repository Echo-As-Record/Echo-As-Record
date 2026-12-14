"""Read an optional private TOML file before the native launcher creates any state."""

import ipaddress
import os
import re
import ssl
import stat
import tomllib
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_LIMIT = 64 * 1024
_XDG = {"config": ".config", "data": ".local/share", "state": ".local/state"}
_FIELDS = {
    "server": {"bind", "port", "external_origin", "tls"},
    "paths": set(_XDG),
    "devices": {"bind"},
    "logging": {"max_size_mb", "keep_files", "level"},
}


class ConfigError(ValueError):
    """Safe to report to the caller; never includes supplied keys, values or paths."""


@dataclass(frozen=True, repr=False)
class Settings:
    env: dict[str, str]
    port: int
    origin: str | None
    max_size_mb: int
    keep_files: int
    level: str
    device_bind: str = "127.0.0.1:0"
    bind: str = "127.0.0.1"
    tls: tuple[Path, Path] | None = None

    @property
    def url(self) -> str:
        if self.tls:
            assert self.origin
            return self.origin
        host = f"[{self.bind}]" if ":" in self.bind else self.bind
        return f"http://{host}" + (f":{self.port}" if self.port != 80 else "")

    def contexts(self) -> tuple[ssl.SSLContext, ssl.SSLContext] | None:
        if not self.tls:
            return None
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        # Trust only the configured chain for the local health check, not system DNS/CAs.
        probe.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        try:
            with _pinned(self.tls[0], public=True) as cert, _pinned(self.tls[1]) as key:
                server.load_cert_chain(cert, key, password=lambda: b"")
                probe.load_verify_locations(cafile=cert)
        except (OSError, ValueError):
            raise ConfigError("cannot load TLS certificate and private key") from None
        return server, probe


def _absolute(value: str) -> Path:
    if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ConfigError("invalid configuration path")
    path = Path(value)
    if path.anchor != "/" or not path.name or ".." in path.parts:
        raise ConfigError("expected an absolute path without traversal")
    return path


def _directory(path: Path) -> int:
    """Walk by descriptor, never following links. The caller closes the returned fd."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            sticky = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky):
                raise ConfigError("untrusted configuration directory")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_root(path: Path) -> None:
    # A new XDG tree may not exist yet. The supervisor validates it again on creation.
    try:
        fd = _directory(path)
    except FileNotFoundError:
        return
    os.close(fd)


@contextmanager
def _pinned(path: Path, *, public: bool = False):
    parent = _directory(path.parent)
    try:
        # Pin the inode without opening a FIFO, terminal or device for I/O.
        fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in ((0, os.getuid()) if public else (os.getuid(),))
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode)
            not in ((0o400, 0o600, 0o444, 0o644) if public else (0o400, 0o600))
            or info.st_size > _LIMIT
        ):
            raise ConfigError("expected a trusted regular file of at most 64 KiB")
        yield f"/proc/self/fd/{fd}"
        if os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise ConfigError("configuration changed while reading")
    finally:
        os.close(fd)


def _read(path: Path, *, optional: bool) -> dict:
    try:
        with _pinned(path) as pinned, open(pinned, "rb") as stream:
            raw = stream.read(_LIMIT + 1)
            if len(raw) != os.fstat(stream.fileno()).st_size or len(raw) > _LIMIT:
                raise ConfigError("configuration changed while reading")
    except FileNotFoundError:
        if optional:
            return {}
        raise ConfigError("explicit configuration file missing") from None
    data = tomllib.loads(raw.decode("utf-8"))
    for section, table in data.items():
        if section not in _FIELDS or not isinstance(table, dict) or table.keys() - _FIELDS[section]:
            raise ConfigError("unknown configuration field or invalid table")
    return data


def _number(value: int, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ConfigError("invalid integer setting")
    return value


def _load(
    env: Mapping[str, str],
    config: Path | None,
    port: int | None,
    origin: str | None,
    *,
    default_port: int = 18186,
    bind: str | None = None,
) -> Settings:
    home = _absolute(env["HOME"])
    _check_root(home)
    # Locate the source once. [paths].config sets the application XDG root, not a redirect.
    if config is None:
        base = _absolute(env.get("XDG_CONFIG_HOME") or str(home / _XDG["config"]))
        data = _read(base / "ear-portable/config.toml", optional=True)
    else:
        data = _read(_absolute(str(config)), optional=False)

    clean = {"HOME": str(home)}
    paths = data.get("paths", {})
    for field, default in _XDG.items():
        key = f"XDG_{field.upper()}_HOME"
        value = paths.get(field, str(home / default))
        if isinstance(value, str) and value.startswith("~/"):
            value = str(home) + value[1:]
        root = _absolute(value)
        if override := env.get(key):
            root = _absolute(override)
        _check_root(root)
        clean[key] = str(root)

    server = data.get("server", {})
    file_port = _number(server.get("port", default_port), 65535)
    if port is None:
        if "EAR_PORT" in env:
            if not re.fullmatch(r"[0-9]{1,5}", env["EAR_PORT"]):
                raise ConfigError("invalid port")
            port = int(env["EAR_PORT"])
        else:
            port = file_port
    file_origin = server.get("external_origin", "")
    if not isinstance(file_origin, str):
        raise ConfigError("external origin must be a string")
    if origin is None:
        origin = env.get("EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN", file_origin)
    if not isinstance(origin, str):
        raise ConfigError("external origin must be a string")
    if bind is None:
        bind = env.get("EAR_BIND", server.get("bind", "127.0.0.1"))
    if not isinstance(bind, str) or "%" in bind:
        raise ConfigError("expected a Web IP address")
    address = ipaddress.ip_address(bind)
    if address.is_multicast or (address.version == 6 and address.ipv4_mapped):
        raise ConfigError("invalid Web IP address")
    tls = None
    if "tls" in server:
        pair = server["tls"]
        if not isinstance(pair, dict) or pair.keys() != {"cert_file", "key_file"} or not origin:
            raise ConfigError("TLS requires external origin, certificate and key")
        tls = _absolute(pair["cert_file"]), _absolute(pair["key_file"])
    elif not address.is_loopback:
        raise ConfigError("non-loopback Web binding requires direct TLS")
    # The supervisor applies the canonical managed HTTPS-origin validator.
    logging = data.get("logging", {})
    level = logging.get("level", "info")
    if level not in ("info", "warning", "error"):
        raise ConfigError("invalid logging level")
    device_bind = data.get("devices", {}).get("bind", "127.0.0.1:0")
    if "devices" in data:
        from portable.devices import validate_bind

        validate_bind(device_bind)
    return Settings(
        device_bind=device_bind,
        bind=str(address),
        tls=tls,
        env=clean,
        port=_number(port, 65535),
        origin=origin or None,
        max_size_mb=_number(logging.get("max_size_mb", 20), 1024),
        keep_files=_number(logging.get("keep_files", 5), 100),
        level=level,
    )


def load(
    env: Mapping[str, str],
    config: Path | None,
    port: int | None,
    origin: str | None,
    *,
    default_port: int = 18186,
    bind: str | None = None,
) -> Settings:
    """CLI > environment > TOML > defaults. Return only the launcher's XDG allowlist."""
    try:
        return _load(env, config, port, origin, default_port=default_port, bind=bind)
    except ConfigError:
        raise
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        # TOML parser and filesystem exceptions can contain arbitrary input.
        pass
    raise ConfigError("cannot read or parse site configuration")
