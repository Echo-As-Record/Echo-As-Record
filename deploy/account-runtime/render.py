#!/usr/bin/env python3
"""Render standalone Compose JSON from a trusted, complete account inventory.

Does not launch containers. Optional preflight inspects the selected daemon.
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ID = re.compile(r"(?=.{1,30}\Z)[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_DOCKER_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,127}")
_BUILTIN_NETWORKS = {"bridge", "host", "none", "ingress", "docker_gwbridge", "default"}
_ENV = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_COMPONENT = r"[A-Za-z0-9_.-]+"
_PATH = re.compile(rf"(?:/{_COMPONENT})+")
_EXECUTABLE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
_TEMP_ENV = dict.fromkeys(("TMPDIR", "TMP", "TEMP"), "/tmp")
_SPECIAL_PATHS = ("/tmp", "/run", "/dev", "/proc", "/sys")
_RESERVED_MOUNTS = (*_SPECIAL_PATHS, "/etc", "/bin", "/sbin", "/usr", "/lib", "/lib64", "/var/run")
_SECRET_DIR = "/run/secrets"


class ConfigError(ValueError):
    """Invalid inventory; errors avoid echoing arbitrary input or launch values."""


def _shape(
    value: Any, at: str, *, required: tuple[str, ...] = (), optional: tuple[str, ...] = ()
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{at}: expected an object")
    missing = set(required) - value.keys()
    if missing:
        raise ConfigError(f"{at}: missing {', '.join(sorted(missing))}")
    if value.keys() - set(required) - set(optional):
        raise ConfigError(f"{at}: unknown field(s)")
    return value


def _match(value: Any, pattern: re.Pattern[str], at: str, expected: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ConfigError(f"{at}: expected {expected}")
    return value


def _id(value: Any, at: str) -> str:
    return _match(value, _ID, at, "a lower-case logical ID (max 30 characters)")


def _table(value: Any, at: str, *, nonempty: bool = False) -> dict[str, Any]:
    if not isinstance(value, dict) or (nonempty and not value):
        raise ConfigError(f"{at}: expected {'a nonempty' if nonempty else 'an'} object")
    for key in value:
        _id(key, f"{at} key")
    return value


def _integer(value: Any, at: str, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ConfigError(f"{at}: expected an integer from 1 to {maximum}")
    return value


def _path(value: Any, at: str) -> str:
    result = _match(value, _PATH, at, "a canonical absolute path with simple components")
    if {".", ".."}.intersection(result.split("/")):
        raise ConfigError(f"{at}: dot path components are not allowed")
    return result


def _overlaps(first: str, second: str) -> bool:
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def _names(value: Any, at: str, pattern: re.Pattern[str], expected: str) -> set[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{at}: expected an array")
    result = {_match(item, pattern, at, expected) for item in value}
    if len(result) != len(value):
        raise ConfigError(f"{at}: duplicate name")
    return result


@dataclass(frozen=True)
class Resource:
    name: str
    account: str | None


def _resources(value: Any, accounts: dict[str, Any]) -> dict[str, dict[str, Resource]]:
    source = _shape(value, "resources", optional=("networks", "volumes", "assets"))
    result: dict[str, dict[str, Resource]] = {}
    names: set[str] = set()
    for kind in ("networks", "volumes", "assets"):
        table = _table(source.get(kind, {}), f"resources.{kind}")
        result[kind] = {}
        for ref, item in table.items():
            at = f"resources.{kind}.{ref}"
            resource = _shape(
                item, at, required=("name",) if kind == "assets" else ("name", "account")
            )
            name = _match(resource["name"], _DOCKER_NAME, f"{at}.name", "an explicit Docker name")
            if name in names:
                raise ConfigError(f"{at}.name: duplicate Docker resource name")
            if kind == "networks" and name in _BUILTIN_NETWORKS:
                raise ConfigError(f"{at}.name: reserved Docker network")
            names.add(name)
            owner = None
            if kind != "assets":
                owner = _id(resource["account"], f"{at}.account")
                if owner not in accounts:
                    raise ConfigError(f"{at}.account: unknown account")
            result[kind][ref] = Resource(name, owner)
    return result


@dataclass(frozen=True)
class Mount:
    target: str
    read_only: bool
    asset: str | None = None


@dataclass(frozen=True)
class Profile:
    service: dict[str, Any]
    mounts: dict[str, Mount]
    environment: set[str]
    secrets: set[str]


def _command(
    value: Any, at: str, mounts: dict[str, Mount], secrets: set[str], *, entrypoint: bool = False
) -> list[str]:
    if not isinstance(value, list) or (entrypoint and not value):
        raise ConfigError(f"{at}: expected {'a nonempty' if entrypoint else 'an'} argv array")
    args = []
    for i, arg in enumerate(value):
        arg_at = f"{at}[{i}]"
        executable = entrypoint and i == 0
        if isinstance(arg, str):
            if any(c in arg for c in "/\\$") or (arg and not arg.isprintable()):
                raise ConfigError(
                    f"{arg_at}: use a reference for paths; interpolation is not allowed"
                )
            if executable:
                _match(arg, _EXECUTABLE, arg_at, "an executable name or image_path reference")
            args.append(arg)
            continue
        ref = _shape(arg, arg_at, optional=("image_path", "secret", "mount"))
        if len(ref) != 1 or (executable and "image_path" not in ref):
            raise ConfigError(f"{arg_at}: expected one path reference (image_path for executable)")
        key, target = next(iter(ref.items()))
        if key == "image_path":
            path = _path(target, arg_at)
            if any(_overlaps(path, reserved) for reserved in _SPECIAL_PATHS) or any(
                _overlaps(path, mount.target) for mount in mounts.values()
            ):
                raise ConfigError(f"{arg_at}: image_path overlaps a runtime mount or system path")
        elif key == "secret":
            name = _match(target, _FILE, arg_at, "a secret file name")
            if name not in secrets:
                raise ConfigError(f"{arg_at}: unknown profile secret")
            path = f"{_SECRET_DIR}/{name}"
        else:
            name = _id(target, arg_at)
            if name not in mounts:
                raise ConfigError(f"{arg_at}: unknown profile mount")
            path = mounts[name].target
        args.append(path)
    return args


def _profile(value: Any, at: str, assets: dict[str, Resource]) -> Profile:
    data = _shape(
        value,
        at,
        required=("image", "argv", "uid", "gid", "cpu_millis", "memory_mib"),
        optional=("entrypoint", "workdir", "mounts", "assets", "environment", "secrets"),
    )
    uid = _integer(data["uid"], f"{at}.uid", 2**31 - 1)
    gid = _integer(data["gid"], f"{at}.gid", 2**31 - 1)
    cpu = _integer(data["cpu_millis"], f"{at}.cpu_millis", 1_000_000)
    memory = _integer(data["memory_mib"], f"{at}.memory_mib", 1_048_576)
    image = _match(data["image"], _IMAGE, f"{at}.image", "a full sha256 image ID")
    env = _names(data.get("environment", []), f"{at}.environment", _ENV, "an environment name")
    if env.intersection(_TEMP_ENV):
        raise ConfigError(f"{at}.environment: temporary-directory environment name is reserved")
    secrets = _names(data.get("secrets", []), f"{at}.secrets", _FILE, "a secret file basename")
    mounts: dict[str, Mount] = {}
    targets: list[str] = list(_RESERVED_MOUNTS)
    asset_refs: set[str] = set()
    for kind in ("mounts", "assets"):
        for slot, value in _table(data.get(kind, {}), f"{at}.{kind}").items():
            mount_at = f"{at}.{kind}.{slot}"
            if slot in mounts:
                raise ConfigError(f"{mount_at}: duplicate mount slot")
            spec = _shape(
                value,
                mount_at,
                required=("target", "resource" if kind == "assets" else "read_only"),
            )
            target = _path(spec["target"], f"{mount_at}.target")
            if any(_overlaps(target, other) for other in targets):
                raise ConfigError(f"{mount_at}.target: overlapping mount or reserved system path")
            targets.append(target)
            if kind == "assets":
                asset = _id(spec["resource"], f"{mount_at}.resource")
                if asset not in assets or asset in asset_refs:
                    raise ConfigError(f"{mount_at}.resource: unknown or duplicate shared asset")
                asset_refs.add(asset)
                mounts[slot] = Mount(target, True, asset)
            else:
                read_only = spec["read_only"]
                if not isinstance(read_only, bool):
                    raise ConfigError(f"{mount_at}.read_only: expected a boolean")
                mounts[slot] = Mount(target, read_only)

    service: dict[str, Any] = {
        "image": image,
        "pull_policy": "never",
        "command": _command(data["argv"], f"{at}.argv", mounts, secrets),
        "user": f"{uid}:{gid}",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "cpus": cpu / 1000,
        "mem_limit": f"{memory}m",
        "tmpfs": ["/tmp:rw,size=16m,mode=1777,noexec,nosuid,nodev"],
    }
    if "entrypoint" in data:
        service["entrypoint"] = _command(
            data["entrypoint"], f"{at}.entrypoint", mounts, secrets, entrypoint=True
        )
    if "workdir" in data:
        workdir = _path(data["workdir"], f"{at}.workdir")
        if any(_overlaps(workdir, path) for path in _SPECIAL_PATHS):
            raise ConfigError(f"{at}.workdir: overlaps a system path")
        service["working_dir"] = workdir
    return Profile(service, mounts, env, secrets)


def _owned(table: dict[str, Resource], ref: Any, account: str, at: str) -> str:
    key = _id(ref, at)
    resource = table.get(key)
    if resource is None or resource.account != account:
        raise ConfigError(f"{at}: resource is not declared for this account")
    return key


def _private_slots(
    value: Any, resources: dict[str, Resource], account: str, at: str
) -> dict[str, str]:
    slots = {
        slot: _owned(resources, ref, account, f"{at}.{slot}")
        for slot, ref in _table(value, at).items()
    }
    if len(set(slots.values())) != len(slots):
        raise ConfigError(f"{at}: use the same logical slot to share a private volume")
    return slots


def _bindings(value: Any, expected: set[str], account: str, at: str) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != expected:
        raise ConfigError(f"{at}: bindings must exactly match the profile names")
    prefix = f"EAR_ACCOUNT_{account.upper().replace('-', '_')}__"
    bindings = {}
    for name, var in value.items():
        var = _match(var, _ENV, at, "an account-scoped environment reference, not a value")
        if not var.startswith(prefix) or _ENV.fullmatch(var[len(prefix) :]) is None:
            raise ConfigError(f"{at}: reference must have prefix {prefix} and a nonempty name")
        bindings[name] = var
    return bindings


def _required(var: str) -> str:
    return "${" + var + ":?}"


def _external(resource: Resource) -> dict[str, str | bool]:
    return {"external": True, "name": resource.name}


def _plan(config: Any) -> tuple[dict[str, Any], dict[str, str]]:
    data = _shape(config, "config", required=("version", "resources", "profiles", "accounts"))
    _integer(data["version"], "version", 1)
    accounts = _table(data["accounts"], "accounts", nonempty=True)
    resources = _resources(data["resources"], accounts)
    profiles = {
        key: _profile(value, f"profiles.{key}", resources["assets"])
        for key, value in _table(data["profiles"], "profiles", nonempty=True).items()
    }
    services: dict[str, Any] = {}
    networks: dict[str, Any] = {}
    volumes: dict[str, Any] = {}
    secrets: dict[str, Any] = {}
    secret_owners: dict[str, str] = {}
    scope_by_var: dict[str, tuple[str, str, str]] = {}
    for account, item in accounts.items():
        at = f"accounts.{account}"
        spec = _shape(item, at, required=("network", "modules"), optional=("volumes",))
        default_net = _owned(resources["networks"], spec["network"], account, f"{at}.network")
        slots = _private_slots(
            spec.get("volumes", {}), resources["volumes"], account, f"{at}.volumes"
        )
        modules = _table(spec["modules"], f"{at}.modules", nonempty=True)
        for name, item in modules.items():
            module_at = f"{at}.modules.{name}"
            module = _shape(
                item,
                module_at,
                required=("profile",),
                optional=("network", "environment", "secrets"),
            )
            profile = profiles.get(_id(module["profile"], f"{module_at}.profile"))
            if profile is None:
                raise ConfigError(f"{module_at}.profile: unknown profile")
            net_ref = _owned(
                resources["networks"],
                module.get("network", default_net),
                account,
                f"{module_at}.network",
            )
            env = _bindings(
                module.get("environment", {}),
                profile.environment,
                account,
                f"{module_at}.environment",
            )
            files = _bindings(
                module.get("secrets", {}), profile.secrets, account, f"{module_at}.secrets"
            )
            local_vars: set[str] = set()
            for kind, bindings in (("environment", env), ("secrets", files)):
                for var in bindings.values():
                    scope = (account, net_ref, kind)
                    if var in local_vars or scope_by_var.setdefault(var, scope) != scope:
                        raise ConfigError(f"{module_at}: colliding host environment reference")
                    local_vars.add(var)

            service_id = f"{account}--{name}"
            net_key = f"net--{net_ref}"
            networks[net_key] = _external(resources["networks"][net_ref])
            service = {
                **profile.service,
                "networks": [net_key],
                "environment": _TEMP_ENV | {key: _required(var) for key, var in env.items()},
            }
            if profile.mounts:
                service["volumes"] = rendered_mounts = []
                for slot, mount in sorted(profile.mounts.items()):
                    if mount.asset is None:
                        if slot not in slots:
                            raise ConfigError(f"{module_at}: missing private volume slot {slot}")
                        ref = slots[slot]
                        key = f"private--{ref}"
                        resource = resources["volumes"][ref]
                    else:
                        key = f"asset--{mount.asset}"
                        resource = resources["assets"][mount.asset]
                    volumes[key] = _external(resource)
                    rendered_mounts.append(
                        {
                            "type": "volume",
                            "source": key,
                            "target": mount.target,
                            "read_only": mount.read_only,
                            "volume": {"nocopy": True},
                        }
                    )
            if files:
                service["secrets"] = rendered_secrets = []
                for index, (target, var) in enumerate(sorted(files.items()), start=1):
                    key = f"{service_id}--secret-{index}"
                    # Compose copies an environment-backed secret via the Engine API,
                    # which Compose rejects for read-only services. Mount a checked file.
                    secrets[key] = {"file": _required(var)}
                    secret_owners[var] = account
                    rendered_secrets.append({"source": key, "target": target})
            services[service_id] = service
    compose = {"services": services, "networks": networks}
    if volumes:
        compose["volumes"] = volumes
    if secrets:
        compose["secrets"] = secrets
    return compose, secret_owners


def render(config: Any) -> dict[str, Any]:
    """Validate the complete inventory and return a standalone Compose model."""
    return _plan(config)[0]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError("JSON contains a duplicate object key")
        result[key] = value
    return result


def _no_constant(_value: str) -> None:
    raise ConfigError("JSON contains a non-finite number")


def load_config(text: str) -> Any:
    """Reject ambiguous JSON keys and nonstandard constants before validation."""
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_no_constant)


def _private_dir(directory: Path) -> bool:
    info = directory.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.geteuid()
    )


def check_secret_files(root: str, owners: Mapping[str, str], environ: Mapping[str, str]) -> None:
    """Preflight staged files on the daemon host, without reading their contents."""
    stage = Path(_path(root, "secret staging root"))
    try:
        if stage.resolve(strict=True) != stage or not _private_dir(stage):
            raise ConfigError(
                "secret staging root must be a real directory owned by caller, mode 0700"
            )
    except (OSError, RuntimeError):
        raise ConfigError("cannot verify secret staging root") from None

    seen: set[tuple[int, int]] = set()
    for var, account in sorted(owners.items()):
        at = f"secret source {var}"
        path = Path(_path(environ.get(var), at))
        directory = stage / account
        if path.parent != directory or not _FILE.fullmatch(path.name):
            raise ConfigError(f"{at}: expected one file directly in its account staging directory")
        try:
            if not _private_dir(directory):
                raise ConfigError(f"{at}: account directory must be owned by caller, mode 0700")
            info = path.lstat()
        except OSError:
            raise ConfigError(f"{at}: cannot verify staged file") from None
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or not info.st_size
        ):
            raise ConfigError(f"{at}: expected a nonempty, singly linked regular file, mode 0600")
        inode = (info.st_dev, info.st_ino)
        if inode in seen:
            raise ConfigError(f"{at}: multiple secret references resolve to the same file")
        seen.add(inode)


def check_docker_resources(config: Any, inspect: Callable[[str, str], dict[str, Any]]) -> None:
    """Check existing owned resources on the selected daemon; never create them."""
    owners = {
        kind: {
            spec["name"]: spec.get("account") for spec in config["resources"].get(kind, {}).values()
        }
        for kind in ("networks", "volumes", "assets")
    }
    compose = render(config)
    ids: set[str] = set()
    mounts: set[str] = set()
    for entry in compose["networks"].values():
        name = entry["name"]
        actual = inspect("network", name)
        identity = actual.get("Id")
        if (
            not isinstance(identity, str)
            or re.fullmatch(r"[0-9a-f]{64}", identity) is None
            or identity in ids
            or actual.get("Name") != name
            or actual.get("Driver") != "bridge"
            or actual.get("Scope") != "local"
            or actual.get("Internal") is not True
            or actual.get("EnableIPv6") is not False
            or (actual.get("Options") or {}).get("com.docker.network.bridge.gateway_mode_ipv4")
            != "isolated"
            or (actual.get("Labels") or {}).get("ear.account") != owners["networks"][name]
        ):
            raise ConfigError(
                "Docker network is not a distinct isolated bridge of its declared account"
            )
        ids.add(identity)
    for key, entry in compose.get("volumes", {}).items():
        name = entry["name"]
        actual = inspect("volume", name)
        mount = actual.get("Mountpoint")
        labels = actual.get("Labels") or {}
        shared = key.startswith("asset--")
        if (
            actual.get("Name") != name
            or actual.get("Driver") != "local"
            or actual.get("Scope") != "local"
            or actual.get("Options") not in (None, {})
            or not isinstance(mount, str)
            or not mount.startswith("/")
            or any(_overlaps(mount, other) for other in mounts)
            or (
                shared and (labels.get("ear.asset") != "shared-readonly" or "ear.account" in labels)
            )
            or (
                not shared
                and (labels.get("ear.account") != owners["volumes"][name] or "ear.asset" in labels)
            )
        ):
            raise ConfigError("Docker volume does not match its declared account or shared asset")
        mounts.add(mount)


def _docker_inspect(kind: str, name: str) -> dict[str, Any]:
    try:
        result = subprocess.run(
            ["docker", kind, "inspect", name],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
        if len(result.stdout) > 262144:
            raise ValueError
        (item,) = load_config(result.stdout.decode("utf-8"))
        if not isinstance(item, dict):
            raise ValueError
        return item
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        raise ConfigError(f"cannot inspect the selected Docker {kind}") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="strict account runtime JSON inventory")
    parser.add_argument("--check-secrets", metavar="ROOT", help="also verify staged secret paths")
    parser.add_argument(
        "--check-docker",
        action="store_true",
        help="verify selected daemon resources without writing",
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config.read_text(encoding="utf-8"))
        compose, owners = _plan(config)
        if args.check_docker:
            check_docker_resources(config, _docker_inspect)
        if args.check_secrets is not None:
            check_secret_files(args.check_secrets, owners, os.environ)
    except json.JSONDecodeError as exc:
        print(f"render: invalid JSON at line {exc.lineno}, column {exc.colno}", file=sys.stderr)
        return 2
    except ConfigError as exc:
        print(f"render: {exc}", file=sys.stderr)
        return 2
    except OSError:
        print("render: cannot read inventory", file=sys.stderr)
        return 2
    except (UnicodeError, ValueError, RecursionError):
        print("render: unsupported JSON input", file=sys.stderr)
        return 2
    print(json.dumps(compose, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
