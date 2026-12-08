#!/usr/bin/env python3
"""Trusted Octopus assembly, not a deployment/cutover tool.

Use --config HOST_CONFIG --assembly ASSEMBLY --binding BINDING
--slot-directory SLOT --mapped --once/--serve. Protected host-0600 JSON only;
no discovery, fallback daemon, trial, remote mode, migration or slot init.
The release supplies the reviewed immutable rootfs, split-UID offline shims,
canonical /ear-c32 API view and OS Docker-TCP/egress exclusions. This module
checks the actual running API, not a copied account store or a UID-only claim.
Default existing mode requires exactly two static households. Explicit fresh mode
requires zero static data accounts and a managed-only API/server configuration;
AccountDirectory bootstraps the administrator. No existing/retained selectors in fresh.
Pass --installation-mode fresh AND binding installation_mode="fresh" to opt in.

Fresh binding v2 permits only --provision-only --once; a new, explicitly bound
account-purge-v1 profile additionally admits a dedicated account-erasure one-shot.
Historical v1 fresh requires the original clean site's protected paths. The v2
lock serializes account maintenance; it does NOT grant access to legacy recording RPC or enforce GPU
ownership. Fresh per-lane assemblies omit recording and extraction selectors.
Existing recording retains its pinned smoke flock AND FairSlot on unknown.
On exit after unknown this process parks until proof-based external slot
recovery; TERM is not permission to release. SIGKILL/host death cannot preserve
kernel flocks: independently exclude the legacy service before such recovery.
No timeout, automatic resolution, kill, data adoption, or spool re-arm.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import stat
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Literal

import fresh_docker_target
import octopus_existing_runtime as existing_runtime
import octopus_mapped_launcher as launch
import offline_execution_lock as offline_lock
import provision_local as local
from clean_network_guard import guard as network_guard
from ear_api.interaction_paths import _directory
from ear_api.upstream import GatewayError
from fair_slot import FairSlot, Readiness
from managed_directory_client import ManagedDirectoryClient
from managed_runtime import MappedRuntime, Report, Runtime, _emit
from mapped_layout_client import MappedLayoutClient
from octopus_mapped_backend import OctopusMappedBackend, _helper_exchange
from provision_accounts import HostConfig, HostInventory, _mapped_fingerprint, read_document
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator
from recording_slot import Result
from warm_api_probe import WarmProbe, worker_script

_ERROR = "octopus mapped assembly unavailable"
_CONFIG = "/ear-c32/api-config/api.json"
_DOCKER = Path("/home/aytony/.local/state/ear-octopus-parallel/bin/docker")
_SOCKET = Path("/run/user/1000/docker.sock")
_SMOKE = Path("/home/aytony/.ear-octopus-parallel/fresh/.offline-gpu-smoke.lock")
_LEGACY_CLEAN = Path("/home/aytony/ear-c32-clean")
_TARGETS = {n: "/ear-c32/" + n for n in ("directory", "registry", "resources", "policy")}


def _started_ns(value: str) -> int:
    # Docker RFC3339Nano, without float/microsecond truncation.
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.([0-9]{1,9}))?Z", value)
    _require(match is not None)
    assert match is not None
    seconds = int(datetime.fromisoformat(match[1] + "+00:00").timestamp())
    return seconds * 10**9 + int((match[2] or "0").ljust(9, "0"))


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_ERROR)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ApiBind(_Strict):
    source: Path
    target: str
    device: int = Field(ge=0, strict=True)
    inode: int = Field(gt=0, strict=True)
    uid: int = Field(ge=0, strict=True)
    gid: int = Field(ge=0, strict=True)
    mode: int = Field(ge=0, strict=True)
    read_only: bool = Field(strict=True)

    @field_validator("source", mode="before")
    @classmethod
    def canonical_source(cls, value):
        launch._path(str(value))
        return value

    @model_validator(mode="after")
    def validate_pin(self):
        launch._path(str(self.source))
        launch._path(self.target)
        _require(stat.S_ISDIR(self.mode))
        _require(self.uid in {1000, 110000} and self.gid == self.uid)
        _require(self.uid != 110000 or stat.S_IMODE(self.mode) == 0o700)
        return self

    def directory_bind(self, *, read_only: bool) -> launch.DirectoryBind:
        return launch.DirectoryBind(
            str(self.source),
            self.target,
            launch.InodePin(self.device, self.inode, self.uid, self.gid, self.mode),
            read_only,
        )


class FreshDocker(_Strict):
    client: str
    socket: str
    daemon_name: str
    client_identity: tuple[StrictInt, ...] = Field(min_length=6, max_length=6)
    socket_identity: tuple[StrictInt, ...] = Field(min_length=6, max_length=6)

    @model_validator(mode="after")
    def selectors(self):
        fresh_docker_target.canonical_path(self.client)
        fresh_docker_target.canonical_path(self.socket)
        fresh_docker_target.check_daemon_name(self.daemon_name)
        return self


_PURGE_PROFILES = ("account-purge-v1", "account-purge-earlink-v1")


class BindingConfig(_Strict):
    installation_mode: Literal["existing", "fresh"] = "existing"
    version: int = Field(ge=1, le=2, strict=True)
    api_container_id: str = Field(pattern=r"\A[a-f0-9]{64}\z")
    api_image_id: str = Field(pattern=r"\Asha256:[a-f0-9]{64}\z")
    api_executable: str
    api_argv: tuple[str, ...]
    api_python: str
    api_config_sha256: str = Field(pattern=r"\A[a-f0-9]{64}\z")
    api_binds: tuple[ApiBind, ...] = Field(min_length=5, max_length=32)
    resource_root: Path
    smoke_device: int = Field(ge=0, strict=True)
    smoke_inode: int = Field(gt=0, strict=True)
    lifecycle_profile: Literal["account-purge-v1", "account-purge-earlink-v1"] | None = None
    device_never_generation: str | None = Field(default=None, pattern=r"\A[0-9a-f]{64}\z")
    device_purge_generation: str | None = Field(default=None, pattern=r"\A[0-9a-f]{64}\z")
    fresh_docker: FreshDocker | None = None
    smoke_path: Path | None = None
    smoke_lock_id: str | None = Field(default=None, pattern=r"\A[0-9a-f]{64}\z")

    @field_validator("smoke_path", mode="before")
    @classmethod
    def canonical_lock_path(cls, value):
        if value is not None:
            launch._path(str(value))
        return value

    @model_validator(mode="after")
    def selectors(self):
        generation = self.version == 2
        _require(not generation or self.installation_mode == "fresh")
        _require(
            (self.lifecycle_profile == "account-purge-v1")
            == (self.device_never_generation is not None)
        )
        _require(
            (self.lifecycle_profile == "account-purge-earlink-v1")
            == (self.device_purge_generation is not None)
        )
        _require(self.lifecycle_profile is None or generation)
        _require(
            (self.smoke_path is not None) == generation
            and (self.smoke_lock_id is not None) == generation
        )
        _require((self.fresh_docker is not None) == generation)
        if self.installation_mode == "fresh" and not generation:
            _require(self.resource_root == _LEGACY_CLEAN / "mapped/resources")
        if self.fresh_docker is not None:
            for b in self.api_binds:
                _require(not Path(self.fresh_docker.socket).is_relative_to(b.source))
                _require(not Path(self.fresh_docker.client).is_relative_to(b.source))
        if self.smoke_path is not None:
            _require(self.smoke_path == offline_lock.fresh_lock_path(self.smoke_path.parent.parent))
        for value in (self.api_executable, self.api_python, str(self.resource_root)):
            launch._path(value)
        _require(len(set(b.target for b in self.api_binds)) == len(self.api_binds))
        _require(len(set(str(b.source) for b in self.api_binds)) == len(self.api_binds))
        _require("serve-multiuser" in self.api_argv and self.api_argv.count("--config") == 1)
        index = self.api_argv.index("--config")
        _require(self.api_argv[index + 1 : index + 2] == (_CONFIG,))
        launch._argv(self.api_argv)
        return self


# Only whitelisted metadata leaves the API; never raw config/env/credentials.
_PROBE_DEFINITIONS = r"""
import hashlib,json,os,stat,sys
from pathlib import Path
from ear_api.models import load_json_object
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile
from ear_api.interaction_paths import _mounts, _require_no_nested_mounts

def probe():
    config,paths=sys.argv[1],json.loads(sys.argv[2])
    # A live API loads this immutable config at start. Any later replace/write,
    # including a same-content replace, invalidates the proof until API restart.
    before=Path(config).stat()
    assert before.st_ctime_ns <= int(sys.argv[3])
    store=PrivateSettingsFile(Path(config),1048576,"unavailable",trusted_parents=True)
    with store.locked(write=False) as fd: raw=store.read(fd)
    after=Path(config).stat()
    keys=("st_dev","st_ino","st_size","st_mtime_ns","st_ctime_ns")
    assert all(getattr(before,k)==getattr(after,k) for k in keys)
    assert raw is not None
    settings=MultiuserSettings.model_validate(load_json_object(raw, authority=False))
    s=dict(x.split(":",1) for x in Path("/proc/self/status").read_text().splitlines() if ":" in x)
    # Docker may repeat the primary gid. This adds no group access; reject every
    # foreign gid. Only the Docker API view permits this; mapped helpers still clear groups.
    assert os.getresuid()==(10001,)*3 and os.getresgid()==(10001,)*3
    assert set(os.getgroups()) <= {10001}
    assert s["NoNewPrivs"].strip()=="1"
    assert all(int(s[k],16)==0 for k in ("CapEff","CapPrm","CapBnd","CapAmb","CapInh"))
    sockets=("/var/run/docker.sock","/run/docker.sock","/run/user/1000/docker.sock")
    assert not any(os.access(p,os.W_OK) for p in sockets)
    pins={}
    mounts=_mounts()
    for p in paths:
        _require_no_nested_mounts(Path(p), mounts)
        i=os.stat(p,follow_symlinks=False)
        assert stat.S_ISDIR(i.st_mode)
        pins[p]=[i.st_dev,i.st_ino,i.st_uid,i.st_gid,i.st_mode]
    return {"version":1,"config_sha256":hashlib.sha256(raw).hexdigest(),
     "mode":settings.mode,"static_accounts":len(settings.accounts),
     "managed_accounts_only":settings.managed_accounts_only,
     "static_subjects":sorted(
         b.subject for a in settings.accounts for b in a.bindings if b.role=="user"),
     "origins":([settings.presentation_settings().public_origin] if settings.managed_accounts_only
                else sorted(set(a.public_origin for a in settings.accounts))),
     "bases":list(settings.approved_model_base_urls),
     "directory":str(settings.account_directory_file),
     "registry":str(settings.managed_runtime_directory),
     "resources":str(settings.managed_runtime_resources_directory),
     "policy":str(settings.account_module_settings_directory),
     "storage_socket":str(settings.managed_storage_socket_directory),"pins":pins}
"""
_API_PROBE = _PROBE_DEFINITIONS + '\nprint(json.dumps(probe(), separators=(",",":")), flush=True)\n'
_WARM_API_PROBE = worker_script(_PROBE_DEFINITIONS)
_INSPECT = """{{json .Id}}
{{json .Image}}
{{json .Path}}
{{json .Args}}
{{json .State}}
{{json .Config.User}}
{{json .HostConfig.ReadonlyRootfs}}
{{json .HostConfig.CapDrop}}
{{json .HostConfig.CapAdd}}
{{json .HostConfig.SecurityOpt}}
{{json .HostConfig.GroupAdd}}
{{json .HostConfig.Privileged}}
{{json .Mounts}}
{{json .HostConfig.NetworkMode}}
{{json .HostConfig.PortBindings}}"""


@dataclass
class ApiView:
    inventory: HostInventory
    binding: BindingConfig
    assembly_path: Path
    warm: WarmProbe | None = None

    def __post_init__(self):
        self._target = None
        self.static_subjects: frozenset[str] = frozenset()
        self._initial_assembly = launch.load_assembly(self.assembly_path)
        self._validate_assembly(self._initial_assembly)

    def _validate_assembly(self, assembly: launch.AssemblyConfig) -> None:
        _require(assembly.host_script == str(Path(launch.__file__).resolve()))
        _require(assembly.host_python == sys.executable)
        inv = self.inventory
        _require(inv.account_directory_file.name == "accounts.json")
        _require(inv.public_origin == "http://127.0.0.1:18186")
        _require(inv.storage_socket_root is not None and inv.api_host_uid == 110000)
        _require(inv.nats_docker_mode == "octopus-rootless" and inv.materials_policy_file is None)
        binds = {b.target: b for b in self.binding.api_binds}
        sources = {
            "directory": inv.account_directory_file.parent,
            "registry": inv.managed_runtime_directory,
            "resources": self.binding.resource_root,
            "policy": inv.policy_root,
        }
        for name, source in sources.items():
            bound = binds[_TARGETS[name]]
            _require(bound.source == source and bound.uid == 110000 and not bound.read_only)
        _require(binds["/ear-c32/api-config"].uid == 110000)
        _require(binds["/ear-c32/api-config"].read_only)
        sockets = [b for b in binds.values() if b.source == inv.storage_socket_root]
        _require(len(sockets) == 1 and sockets[0].uid == 1000)
        _require(sockets[0].target == "/ear-c32/storage-sockets" and sockets[0].read_only)
        _require(stat.S_IMODE(sockets[0].mode) == 0o710)
        host = inv.managed_runtime_resources_directory.parent
        if self.binding.version == 2:
            _require(self.binding.smoke_path == offline_lock.fresh_lock_path(host))
            if self.binding.lifecycle_profile is not None:
                # Specifically the new stock seven-bind, device-never installation;
                # never assume that another fresh topology contains no user data.
                _require(
                    host.name == "host"
                    and inv.managed_runtime_resources_directory == host / "lanes"
                )
                private = host.parent / "private"
                names = {*_TARGETS, "api-run", "api-config", "storage-sockets"}
                if self.binding.lifecycle_profile == "account-purge-earlink-v1":
                    names.add("device-rpc")
                _require(set(binds) == {"/ear-c32/" + n for n in names})
                for n in names:
                    b = binds["/ear-c32/" + n]
                    _require(
                        b.source
                        == (private / n if n == "storage-sockets" else private / "mapped" / n)
                    )
                    _require(b.read_only == (n in {"api-config", "storage-sockets", "device-rpc"}))
                    _require(b.uid == (1000 if n == "storage-sockets" else 110000))
        elif self.binding.installation_mode == "fresh":
            # Never infer this historical exception from arbitrary dev/inode pins.
            _require(inv.managed_runtime_resources_directory == _LEGACY_CLEAN / "host/lanes")
            _require(inv.account_directory_file == _LEGACY_CLEAN / "mapped/directory/accounts.json")
            _require(inv.managed_runtime_directory == _LEGACY_CLEAN / "mapped/registry")
            _require(inv.policy_root == _LEGACY_CLEAN / "mapped/policy")
            _require(inv.storage_socket_root == _LEGACY_CLEAN / "storage-sockets")
            _require(binds["/ear-c32/api-config"].source == _LEGACY_CLEAN / "mapped/api-config")
        for b in binds.values():
            _require(not host.is_relative_to(b.source) and not b.source.is_relative_to(host))
        directory = assembly.select("directory")
        _require(directory.entrypoint == "/opt/ear-c32/managed_directory_worker.py")
        _require(directory.arguments == ("/ear-c32/directory/accounts.json",))
        _require(directory.binds == (binds["/ear-c32/directory"].directory_bind(read_only=False),))
        device_rpc = binds.get("/ear-c32/device-rpc")
        if device_rpc is not None:
            _require(
                self.binding.version == 2 and device_rpc.read_only and device_rpc.uid == 110000
            )
            _require(device_rpc.source == host.parent / "private/mapped/device-rpc")
        # The networkless API may reach its own module by a private socket. Account
        # provisioning/layout workers need neither the mount nor the authority.
        helpers = tuple(b for b in binds.values() if b is not device_rpc)
        purge_specs = [
            s
            for s in assembly.launches
            if s.operation == "layout" and s.extra_argv == ("purge", _CONFIG)
        ]
        # Untagged v2 must never acquire a writable purge selector. Tagged v2
        # uses an independent maintenance invocation, never recording dispatch.
        _require(
            not purge_specs
            or (self.binding.installation_mode, self.binding.version) == ("fresh", 1)
            or self.binding.lifecycle_profile in _PURGE_PROFILES
        )
        if self.binding.lifecycle_profile is not None:
            _require(len(purge_specs) == 1)
        for op in ("prepare", "verify", "publish", *(("purge",) if purge_specs else ())):
            spec = assembly.select("layout", extra_argv=(op, _CONFIG))
            _require(spec.entrypoint == "/opt/ear-c32/mapped_lane_layout.py")
            _require(spec.arguments == (op, _CONFIG))
            writable = (
                {"/ear-c32/registry", "/ear-c32/resources", "/ear-c32/policy", "/ear-c32/materials"}
                if op == "purge"
                else {"/ear-c32/directory", "/ear-c32/registry", "/ear-c32/resources"}
            )
            expected = {
                b.target: b.directory_bind(read_only=b.target not in writable)
                for b in helpers
                if b.target != "/ear-c32/api-run" or not (purge_specs or device_rpc)
            }
            if self.binding.lifecycle_profile == "account-purge-earlink-v1":
                projection = str(host.parent / "private/mapped/layout-config")
                expected["/ear-c32/api-config"] = launch.DirectoryBind(
                    projection,
                    "/ear-c32/api-config",
                    launch.InodePin.capture(os.stat(projection, follow_symlinks=False)),
                    True,
                )
            if op == "purge":
                _require(
                    all(
                        not b.read_only and b.uid == 110000 for b in helpers if b.target in writable
                    )
                )
            _require({b.target: b for b in spec.binds} == expected)
        for op in ("service_prepare", "service_verify"):
            spec = assembly.select(op)
            _require(
                spec.entrypoint == "/opt/ear-c32/octopus_mapped_worker.py" and not spec.arguments
            )
            expected = {
                _TARGETS[n]: binds[_TARGETS[n]].directory_bind(
                    read_only=n != "resources" or op != "service_prepare"
                )
                for n in _TARGETS
            }
            _require({b.target: b for b in spec.binds} == expected)
        # Six fresh selectors remain untouched. Existing selectors use a fixed
        # read-only worker, not backend provisioning or arbitrary JSON commands.
        extra = [s for s in assembly.launches if s.extra_argv[:1] == ("existing",)]
        self.existing_subjects = frozenset(s.subject for s in extra if s.subject is not None)
        if self.binding.installation_mode == "fresh":
            _require(not extra)
        if extra:
            _require(len(self.existing_subjects) == 2 and len(extra) == 7)
            catalog = assembly.select("service_verify", extra_argv=("existing", "catalog"))
            common = {b.target: b for b in catalog.binds}
            for target in ("/ear-c32/directory", "/ear-c32/policy", "/ear-c32/api-config"):
                _require(common[target] == binds[target].directory_bind(read_only=True))
            _require("/ear-c32/existing" in common)
            for b in common.values():
                _require(b.read_only and not b.storage_socket and not b.recording_socket)
                _require(not host.is_relative_to(Path(b.source)))
                _require(not Path(b.source).is_relative_to(host))
                if b.target in binds:
                    _require(b == binds[b.target].directory_bind(read_only=True))
            expected = {(None, "catalog")} | {
                (subject, action)
                for subject in self.existing_subjects
                for action in ("verify", "recording", "extraction")
            }
            _require({(s.subject, s.extra_argv[-1]) for s in extra} == expected)
            for spec in extra:
                _require(
                    spec.operation == "service_verify"
                    and spec.entrypoint == existing_runtime._ENTRYPOINT
                )
                _require(spec.extra_argv == ("existing", spec.extra_argv[-1]))
                _require(
                    spec.arguments == existing_runtime.arguments(spec.extra_argv[-1], spec.subject)
                )
                _require(spec.binds == catalog.binds)
        retained = [s for s in assembly.launches if s.operation == "retained_probe"]
        if self.binding.installation_mode == "fresh":
            _require(not retained)
        _require(len({s.extra_argv for s in retained}) == len(retained))
        for spec in retained:
            _require(spec.subject in self.existing_subjects)
            catalog = assembly.select("service_verify", extra_argv=("existing", "catalog"))
            common = {b.target: b for b in catalog.binds}
            for b in spec.binds:
                if type(b) is launch.DirectoryBind:
                    _require(b == common[b.target] and b.read_only)
        _require(len(assembly.launches) == 6 + len(extra) + len(retained) + len(purge_specs))

    def retained_probe_argv(self, subject: str, role: str) -> tuple[str, ...]:
        """Next-integration API: attested original-path probe, NOT an execution permit.

        Only pre-registered recording/extraction roles of a static existing account
        can be selected. Existing resolvers and their all-RO selectors are unchanged.
        Success proves filesystem posture only; it cannot establish original DNS,
        Storage identity, peer authorization, legacy-owner exclusion or slot grant.
        """
        self()
        _require(subject in self.static_subjects and subject in self.existing_subjects)
        _require(role in {"recording", "extraction"})
        return launch.build_argv(self.assembly_path, "retained_probe", subject, (role,))

    def docker_target(self):
        if self._target is None:
            if self.binding.version == 2:
                selected = self.binding.fresh_docker
                _require(selected is not None)
                assert selected is not None
                self._target = local._broker_target(
                    "octopus-rootless", fresh=selected.model_dump(mode="json")
                )
            else:
                self._target = local._broker_target("octopus-rootless")
                _require(self._target.client == _DOCKER and self._target.socket == _SOCKET)
        return self._target

    def _docker(self, *args: str):
        return local._docker(*args, target=self.docker_target())

    def _inspect(self) -> dict:
        result = self._docker(
            "container", "inspect", "--format", _INSPECT, self.binding.api_container_id
        )
        _require(result.returncode == 0 and len(result.stdout) <= 65536)
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        names = (
            "id",
            "image",
            "path",
            "args",
            "state",
            "user",
            "readonly",
            "drop",
            "add",
            "security",
            "groups",
            "privileged",
            "mounts",
            "network",
            "ports",
        )
        _require(len(rows) == len(names))
        result = dict(zip(names, rows, strict=True))
        state = result["state"]
        _require(type(state) is dict)
        # Health.Log is a rolling log, not process or mount identity.
        result["state"] = {
            k: state.get(k) for k in ("Pid", "StartedAt", "Running", "Restarting", "Paused", "Dead")
        }
        return result

    def _process(self, pid: int) -> None:
        _require(type(pid) is int and pid > 1)
        root = Path("/proc") / str(pid)
        for name in ("uid_map", "gid_map"):
            launch.parse_id_map((root / name).read_text(encoding="ascii"))
        fields = dict(
            line.split(":", 1) for line in (root / "status").read_text().splitlines() if ":" in line
        )
        _require(tuple(map(int, fields["Uid"].split())) == (110000,) * 4)
        _require(tuple(map(int, fields["Gid"].split())) == (110000,) * 4)
        # Exact effective group-set equivalence: empty or primary only. Never
        # accept host 1000, another mapped gid, or Docker GroupAdd privileges.
        _require(set(map(int, fields["Groups"].split())) <= {110000})
        _require(fields["NoNewPrivs"].strip() == "1")
        _require(
            all(int(fields[k], 16) == 0 for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"))
        )

    def _mounts(self, current: object) -> None:
        _require(type(current) is list and len(current) == len(self.binding.api_binds))
        assert isinstance(current, list)
        actual = {}
        for item in current:
            _require(type(item) is dict and item["Type"] == "bind")
            _require(item["Destination"] not in actual and item["Propagation"] == "rprivate")
            actual[item["Destination"]] = item
        for b in self.binding.api_binds:
            item = actual[b.target]
            _require(item["Source"] == str(b.source) and item["RW"] is (not b.read_only))
            with _directory(b.source, metadata_only=True) as fd:
                i = os.fstat(fd)
            _require(
                (i.st_dev, i.st_ino, i.st_uid, i.st_gid, i.st_mode)
                == (b.device, b.inode, b.uid, b.gid, b.mode)
            )

    def __call__(self) -> None:
        self._verify()

    def preflight_no_network(self) -> None:
        """API-only proof under Docker network=none; NOT helper admission.

        A held assembly can be inspected without claiming host egress enforcement.
        Runtime/backends keep calling __call__, which still requires that policy.
        """
        self._verify(api_only=True)

    def _verify(
        self, *, api_only: bool = False, subject: str | None = None, listing: str | None = None
    ) -> dict | None:
        try:
            _require(sys.platform == "linux" and os.geteuid() == os.getegid() == 1000)
            _require(launch.load_assembly(self.assembly_path) == self._initial_assembly)
            if not api_only:
                launch._check_network(self._initial_assembly)
            with launch._open_chain(self._initial_assembly.rootfs, protected=True) as fd:
                self._initial_assembly.rootfs_pin.check(os.fstat(fd))
            before = self._inspect()
            if api_only or self.binding.installation_mode == "fresh":
                _require(before["network"] == "none" and not before["ports"])
            b = self.binding
            _require(before["id"] == b.api_container_id and before["image"] == b.api_image_id)
            _require(before["path"] == b.api_executable and tuple(before["args"]) == b.api_argv)
            _require(before["state"]["Running"] is True and not before["state"]["Restarting"])
            _require(not before["state"].get("Paused") and not before["state"].get("Dead"))
            _require(before["user"] == "10001:10001" and before["readonly"] is True)
            _require(set(before["drop"] or ()) == {"ALL"} and not before["add"])
            _require(not before["groups"] and before["privileged"] is False)
            _require(set(before["security"] or ()) == {"no-new-privileges:true"})
            self._process(before["state"]["Pid"])
            self._mounts(before["mounts"])
            paths = json.dumps([m.target for m in b.api_binds], separators=(",", ":"))
            started = str(_started_ns(before["state"]["StartedAt"]))

            def args(script):
                return (
                    "--user",
                    "10001:10001",
                    b.api_container_id,
                    b.api_python,
                    "-I",
                    "-B",
                    "-c",
                    script,
                    _CONFIG,
                    paths,
                    started,
                )

            status = None
            if self.warm is not None and not api_only:
                target = self.docker_target()
                _require(b.installation_mode == "fresh" and target.client is not None)
                local._check_octopus_target(target)
                reply = self.warm.query(
                    before["state"]["Pid"],
                    (
                        str(target.client),
                        "--config",
                        "/proc/self/fd",
                        "--host",
                        "unix://" + str(target.socket),
                        "exec",
                        "-i",
                        *args(_WARM_API_PROBE),
                    ),
                    subject=subject,
                    **({"listing": listing} if listing else {}),
                )
                if type(reply) is not list or len(reply) != 2:
                    raise ValueError(_ERROR)
                info, status = reply
                _require(
                    status is None if subject is None and listing is None else type(status) is dict
                )
                local._check_octopus_target(target)
            else:
                _require(subject is None and listing is None)
                result = self._docker("exec", *args(_API_PROBE))
                _require(result.returncode == 0 and len(result.stdout) <= 16384)
                info = json.loads(result.stdout)
            if type(info) is not dict or (status is not None and type(status) is not dict):
                raise ValueError(_ERROR)
            _require(
                set(info)
                == {
                    "version",
                    "config_sha256",
                    "mode",
                    "static_accounts",
                    "managed_accounts_only",
                    "static_subjects",
                    "origins",
                    "bases",
                    "directory",
                    "registry",
                    "resources",
                    "policy",
                    "storage_socket",
                    "pins",
                }
            )
            _require(info["version"] == 1 and info["config_sha256"] == b.api_config_sha256)
            fresh = b.installation_mode == "fresh"
            count = 0 if fresh else 2
            _require(info["mode"] == "production")
            _require(type(info["static_accounts"]) is int and info["static_accounts"] == count)
            _require(info["managed_accounts_only"] is fresh)
            subjects = info["static_subjects"]
            _require(type(subjects) is list and len(subjects) == count)
            _require(
                all(
                    type(s) is str and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", s)
                    for s in subjects
                )
            )
            _require(len(set(subjects)) == count)
            _require(info["origins"] == [self.inventory.public_origin])
            _require(info["bases"] == list(self.inventory.approved_model_base_urls))
            for name, target in _TARGETS.items():
                _require(info[name] == target + ("/accounts.json" if name == "directory" else ""))
            socket_mount = next(
                m for m in b.api_binds if m.source == self.inventory.storage_socket_root
            )
            _require(info["storage_socket"] == socket_mount.target)
            expected = {
                m.target: [
                    m.device,
                    m.inode,
                    10001 if m.uid == 110000 else 0,
                    10001 if m.gid == 110000 else 0,
                    m.mode,
                ]
                for m in b.api_binds
            }
            _require(info["pins"] == expected)
            _require(self._inspect() == before)
            self.static_subjects = frozenset(subjects)
            if self.existing_subjects:
                _require(self.existing_subjects == self.static_subjects)
            return status
        except Exception:
            if self.warm is not None:
                self.warm.close()
            raise ValueError(_ERROR) from None


class SmokeLock:
    """Consume, never initialize or re-pin, the mode-specific protected inode."""

    def __init__(self, binding: BindingConfig):
        self.binding = binding
        self.fd: int | None = None
        self.unknown = False

    def acquire(self) -> bool:
        _require(self.fd is None)
        if self.binding.version == 2:
            path = self.binding.smoke_path
            _require(path is not None)
            assert path is not None
            self.fd = offline_lock.acquire_fresh_lock(
                path.parent.parent, self.binding.model_dump(mode="json")
            )
            return self.fd is not None
        with _directory(_SMOKE.parent, trusted_parents=True) as parent:
            fd = os.open(
                _SMOKE.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
            )
            try:
                i = os.fstat(fd)
                _require(stat.S_ISREG(i.st_mode) and i.st_nlink == 1)
                _require((i.st_uid, i.st_gid, stat.S_IMODE(i.st_mode)) == (1000, 1000, 0o600))
                _require(
                    (i.st_dev, i.st_ino) == (self.binding.smoke_device, self.binding.smoke_inode)
                )
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                current = os.stat(_SMOKE.name, dir_fd=parent, follow_symlinks=False)
                _require((current.st_dev, current.st_ino) == (i.st_dev, i.st_ino))
                self.fd = fd
                fd = -1
                return True
            finally:
                if fd >= 0:
                    os.close(fd)

    def release(self) -> None:
        _require(not self.unknown)
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def park(self, slot: Path) -> None:
        _require(self.unknown and self.fd is not None)
        previous = {}
        try:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                previous[sig] = signal.signal(sig, lambda *_: None)
            while True:
                try:
                    resolved = FairSlot(slot, ()).pending() is None
                except Exception:
                    resolved = False
                if resolved:
                    self.unknown = False
                    self.release()
                    return
                time.sleep(1)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


class OctopusRuntime(Runtime):
    def __init__(
        self,
        *args,
        smoke: SmokeLock,
        provision_only: bool = False,
        helper_pool=None,
        account_purge=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.helper_pool = helper_pool
        self.smoke = smoke
        self.provision_only = provision_only
        self.account_purge = account_purge
        self._purge_stamp = None
        self._purge_poll = 0.0

    def _purge_pass(self, inventory, mapped, fingerprint, stop, *, services=None, held=None):
        from account_purge_dispatch import DeviceResources, dispatch, journal_root
        from fresh_lane_purge import purge_fresh_lane
        from mapped_cleanup_services import FreshServices
        from mapped_layout_client import MappedPurgeAdapter

        # A single read-only probe on directory change (or to recheck a lease
        # still draining). Do not repeatedly fork a helper on every idle pass.
        info = inventory.account_directory_file.parent.stat(follow_symlinks=False)
        stamp = (info.st_dev, info.st_ino, info.st_ctime_ns)
        if held is None and stamp == self._purge_stamp and time.monotonic() < self._purge_poll:
            return "idle"
        self._purge_stamp = stamp
        self._purge_poll = time.monotonic() + 5
        mapped.check_launches(inventory)

        def execute(ticket, guard, initialization):
            logical, physical, revision = ticket
            view = mapped.backend.attest
            _require(isinstance(view, ApiView) and view.binding.installation_mode == "fresh")
            _require(not view.existing_subjects)
            fresh = view.binding.version == 2
            _require((held is not None) == fresh == self.provision_only)
            if fresh:
                from v2_purge_scope import database_cluster

                _require(services is not None and view.binding.lifecycle_profile in _PURGE_PROFILES)
                target = view.docker_target()
                _require(target.fresh)
                cluster = database_cluster(view, inventory)
            else:
                target = cluster = None
            purge_fresh_lane(
                inventory,
                logical_subject=logical,
                physical_subject=physical,
                revision=revision,
                journal_root=journal_root(inventory.managed_runtime_resources_directory),
                mapped_resource_root=mapped.layout.resource_root,
                guard=guard,
                services=services or FreshServices(mapped.backend, self.slot_directory, self.smoke),
                broker_target=target,
                database_cluster=cluster,
                mapped=MappedPurgeAdapter(mapped.layout, logical, physical, revision),
                devices=DeviceResources(view, logical, physical, revision),
                never_initialized=initialization == "uninitialized",
                pending_without_plan=initialization == "pending",
            )

        status = dispatch(self, inventory, mapped, fingerprint, stop, execute=execute, held=held)
        if status != "idle" and held is None:
            _emit(Report("purge_" + status))
        return status

    def run(self, *, serve, stop, report):
        if self.account_purge and self.smoke.binding.version == 1:
            _require(
                serve
                and not self.provision_only
                and self.smoke.binding.version == 1
                and self.smoke.binding.installation_mode == "fresh"
            )
        if self.config.enabled and self.smoke.binding.version == 2:
            if self.account_purge:
                _require(
                    self.smoke.binding.lifecycle_profile in _PURGE_PROFILES
                    and self.config.module_extensions is None
                    and self._standby is None
                )
            # No fresh per-request RPC capability: a generation flock is not a
            # substitute. Permit only bounded, mapped account service preparation.
            _require(
                self.provision_only
                and not serve
                and self.mapped is not None
                and self.helper_pool is None
            )
        if (
            self.smoke.binding.version == 1
            or not self.provision_only
            or not self.config.enabled
            or stop.is_set()
        ):
            return super().run(serve=serve, stop=stop, report=report)
        # Bound maintenance is a foreground one-shot, not an unbounded claim on
        # the execution lock. Take it BEFORE the owner/standby/reconcile paths.
        _require(self.smoke.binding.installation_mode == "fresh" and not serve)
        if not self.smoke.acquire():
            result = Report("offline_lock_busy")
            report(result)
            return result
        try:
            # A dropped kernel flock (e.g. after host loss) is not durable proof
            # that the previous recording drained. Never clear/repair the slot.
            if self.account_purge:
                from mapped_cleanup_services import _dispatch_quiet

                if (
                    self.mapped is None
                    or getattr(self.mapped.backend, "purge_only", False) is not True
                ):
                    raise ValueError(_ERROR)
                _dispatch_quiet(self.mapped.backend)
            _require(FairSlot(self.slot_directory, ()).pending() is None)
            return super().run(serve=False, stop=stop, report=report)
        finally:
            self.smoke.release()

    def _mapped_pass(self, inventory, mapped, fingerprint, stop):
        # Runtime.run already acquired the sole inventory owner lock. Warm no
        # per-account service, only fixed global helper launchers after attestation.
        if self.helper_pool is not None and self.helper_pool.token is None:
            mapped.check_launches(inventory)
            self.helper_pool.__enter__()
        if self.account_purge and self.provision_only:
            from mapped_cleanup_services import FreshServices

            _require(self.smoke.binding.version == 2 and self.smoke.fd is not None)
            services = FreshServices(mapped.backend, self.slot_directory, self.smoke)
            from v2_purge_scope import verify_genesis

            with services.v2_scope() as held:
                verify_genesis(getattr(mapped.backend, "attest", None))
                status = self._purge_pass(
                    inventory, mapped, fingerprint, stop, services=services, held=held
                )
            return Report("done" if status in {"idle", "completed"} else "purge_" + status)
        if self.account_purge and not stop.is_set():
            try:
                self._purge_pass(inventory, mapped, fingerprint, stop)
            except Exception:
                # A purge helper that cannot read its queue (or lost a final CAS
                # reply) does not authorize deletion, nor should it stop signups
                # for every other account. The normal pass attests its own view.
                _emit(Report("purge_unavailable"))
        if not self.provision_only:
            return super()._mapped_pass(inventory, mapped, fingerprint, stop)

        def check_view():
            mapped.check_launches(inventory)
            _require(_mapped_fingerprint(inventory, mapped.layout.resource_root) == fingerprint)

        # Explicit fresh maintenance mode, not a readiness shortcut: use the
        # unchanged backend/read-back/publication path, but never select workers.
        # Runtime.run still holds the owner lock and checks durable slot state.
        _require(mapped.existing is None and not mapped.reserved_subjects())
        check_view()
        _, provisioning = self._reconcile(
            inventory,
            mapped.directory,
            mapped.backend,
            stop,
            layout=mapped.layout,
            check_view=check_view,
        )
        check_view()
        status = (
            "stopped"
            if stop.is_set()
            else (
                "degraded"
                if any(v in {"retry", "unknown"} for v in provisioning.values())
                else "done"
            )
        )
        return Report(status, provisioning)

    def _mapped_recording(self, active, work, eligible, check_view, stop, **kwargs):
        _require(self.smoke.binding.version == 1)
        if self.smoke.unknown:
            pending = FairSlot(self.slot_directory, ()).pending()
            if pending is not None:
                return Result("slot_held", pending.lane)
            self.smoke.unknown = False  # Explicit external recovery, never auto-resolve.
            self.smoke.release()
        if stop.is_set():
            return Result("stopped")
        if not self.smoke.acquire():
            return Result("busy")
        deadline = [0.0]

        def bounded_view():
            deadline[0] = time.monotonic() + 540
            check_view()
            _require(time.monotonic() < deadline[0])

        def bound(entry):
            def probe():
                if time.monotonic() >= deadline[0]:
                    return Readiness.UNKNOWN
                result = entry.recording_probe()
                return result if time.monotonic() < deadline[0] else Readiness.UNKNOWN

            return replace(entry, recording_probe=probe)

        bounded = {name: bound(entry) for name, entry in work.items()}
        try:
            result = super()._mapped_recording(
                active, bounded, eligible, bounded_view, stop, **kwargs
            )
            try:
                held = FairSlot(self.slot_directory, ()).pending() is not None
            except Exception:
                held = True
            self.smoke.unknown = held or result.status in {"unknown", "commit_unknown"}
            return result
        except BaseException:
            self.smoke.unknown = True
            raise
        finally:
            if not self.smoke.unknown:
                self.smoke.release()


class DrainingDirectoryClient(ManagedDirectoryClient):
    """Bounded framing; join even a failed helper exchange, never kill PID 1."""

    status_view: ApiView | None = None

    def _call(self, op, **args):
        if self.status_view is None or op not in (
            "runtime_status",
            "pending_initializations",
            "snapshot",
        ):
            return super()._call(op, **args)
        try:
            if op == "runtime_status":
                subject = args.get("subject")
                if not isinstance(subject, str):
                    raise ValueError(_ERROR)
                reply = self.status_view._verify(subject=subject)
            else:
                cursor = args.get("cursor", "")
                if not isinstance(cursor, str):
                    raise ValueError(_ERROR)
                listing = op + (":" + cursor if cursor else "")
                reply = self.status_view._verify(listing=listing)
        except ValueError:
            reply = None
        if type(reply) is dict and type(reply.get("v")) is int and reply["v"] == 1:
            if op == "runtime_status" and reply == {"v": 1, "error": "not_found"}:
                raise GatewayError(404, "account_not_found")
            if reply.keys() == {"v", "op", "result"} and reply["op"] == op:
                return reply["result"]  # runtime_status validates both enums
        raise GatewayError(503, "account_directory_unavailable")

    def _exchange(self, data: bytes) -> bytes:
        from managed_directory_worker import REPLY_LIMIT, REQUEST_LIMIT

        _require(len(data) <= REQUEST_LIMIT)
        result = _helper_exchange(self._argv, data, directory_projection=True)
        raw = (json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode()
        _require(len(raw) <= REPLY_LIMIT)
        return raw


class DrainingLayoutClient(MappedLayoutClient):
    def _exchange(self, operation, data):
        _require(len(data) <= 1024)
        result = _helper_exchange((*self.launcher, operation, str(self.api_config)), data)
        raw = (json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n").encode()
        _require(len(raw) <= (96 if operation == "purge" else 64))
        return raw


def assemble(
    inventory: HostInventory,
    assembly_path: Path,
    binding: BindingConfig,
    *,
    warm: WarmProbe | None = None,
    purge_only: bool = False,
) -> MappedRuntime:
    if purge_only:
        _require(
            binding.version == 2 and binding.lifecycle_profile in _PURGE_PROFILES and warm is None
        )
    view = ApiView(inventory, binding, assembly_path)
    view.warm = warm
    directory = DrainingDirectoryClient(launch.build_argv(assembly_path, "directory"))
    directory._check_target = view
    if warm is not None:
        _require(binding.installation_mode == "fresh")
        directory.status_view = view

    def verified(inv, resources, argv, config):
        _require(
            inv is inventory and resources == binding.resource_root and config == Path(_CONFIG)
        )
        fixed = launch.build_argv(assembly_path, "layout", extra_argv=("verify", _CONFIG))[:-2]
        _require(argv == fixed)
        _require(directory._argv == launch.build_argv(assembly_path, "directory"))
        view()
        network_guard(
            inv.managed_runtime_resources_directory,
            register=not purge_only,
            fresh=binding.version == 2,
        )
        return True

    def unclaimed(subject):
        view()
        _require(bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject)))
        reply = _helper_exchange(
            launch.build_argv(assembly_path, "service_verify"),
            json.dumps({"version": 1, "op": "unclaimed", "subject": subject}).encode(),
        )
        return reply == {"status": "unclaimed"}

    layout = DrainingLayoutClient(
        inventory,
        binding.resource_root,
        launch.build_argv(assembly_path, "layout", extra_argv=("verify", _CONFIG))[:-2],
        Path(_CONFIG),
        verified,
        unclaimed,
    )
    backend = OctopusMappedBackend(
        inventory,
        assembly_path=assembly_path,
        attest=view,
        layout=layout,
        fresh_network=binding.version == 2,
        broker_target=view.docker_target if binding.version == 2 else None,
        purge_only=purge_only,
    )
    existing = (
        existing_runtime.assemble_existing(assembly_path, view) if view.existing_subjects else None
    )
    return MappedRuntime(
        directory,
        layout,
        backend,
        existing=existing,
        # Fresh has no reserved static lanes. Every check_view still attests zero
        # accounts; generic existing-mode cardinality and unknown checks stay intact.
        static_subjects=(lambda: view.static_subjects)
        if binding.installation_mode == "existing"
        else None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("config", "assembly", "binding", "slot-directory"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--mapped", action="store_true", required=True)
    parser.add_argument("--installation-mode", choices=("existing", "fresh"), default="existing")
    parser.add_argument(
        "--provision-only",
        action="store_true",
        help="fresh reconcile only; never dispatch recording/extraction/materials",
    )
    parser.add_argument(
        "--account-purge",
        action="store_true",
        help="consume administrator-confirmed purge requests on an attested fresh installation",
    )
    parser.add_argument("--warm-helper-limit", type=int, choices=range(7), default=0)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--once", action="store_true")
    action.add_argument("--serve", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    old_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    smoke = None
    warm = None
    helper_pool = None
    stop = Event()
    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        previous[sig] = signal.signal(sig, lambda *_: stop.set())
    try:
        for path in (args.config, args.assembly, args.binding):
            launch._protected_bytes(str(path))
        config = HostConfig.model_validate(read_document(args.config))
        if not config.enabled:
            _emit(Report("disabled"))
            return 1 if args.account_purge else 0  # Disabled is not an idle eraser proof.
        _require(config.inventory is not None)
        assert config.inventory is not None
        binding = BindingConfig.model_validate(read_document(args.binding))
        _require(binding.installation_mode == args.installation_mode)
        if binding.installation_mode == "fresh" and binding.version == 1:
            legacy_host = _LEGACY_CLEAN / "host"
            _require(
                (args.config, args.assembly, args.binding, args.slot_directory)
                == (
                    legacy_host / "inventory.json",
                    legacy_host / "assembly.json",
                    legacy_host / "binding.json",
                    legacy_host / "slot",
                )
            )
        if binding.version == 2:
            _require(args.provision_only and args.once and args.warm_helper_limit == 0)
            if args.account_purge:
                host = config.inventory.managed_runtime_resources_directory.parent
                _require(
                    binding.lifecycle_profile in _PURGE_PROFILES
                    and (args.config, args.assembly, args.binding, args.slot_directory)
                    == (
                        host / "account-only.json",
                        host / "admitted-assembly.json",
                        host / "binding.json",
                        host / "slot",
                    )
                )
            offline_lock.fresh_lock_fields(
                config.inventory.managed_runtime_resources_directory.parent,
                binding.model_dump(mode="json"),
            )
        _require(not args.provision_only or binding.installation_mode == "fresh")
        _require(
            not args.account_purge
            or binding.version == 2
            or (args.serve and not args.provision_only and binding.installation_mode == "fresh")
        )
        if args.warm_helper_limit:
            from warm_mapped_helpers import WarmPool

            _require(
                args.serve and binding.installation_mode == "fresh" and not args.provision_only
            )
            helper_pool = WarmPool(args.assembly, max_idle=args.warm_helper_limit)
        warm = WarmProbe() if args.serve and binding.installation_mode == "fresh" else None
        mapped = assemble(
            config.inventory,
            args.assembly,
            binding,
            warm=warm,
            purge_only=args.account_purge and binding.version == 2,
        )
        smoke = SmokeLock(binding)
        for name in tuple(os.environ):
            if name.startswith("PG"):
                del os.environ[name]
        result = OctopusRuntime(
            config,
            args.slot_directory,
            mapped=mapped,
            smoke=smoke,
            provision_only=args.provision_only,
            account_purge=args.account_purge,
            helper_pool=helper_pool,
        ).run(
            serve=args.serve,
            stop=stop,
            report=_emit,
        )
        if binding.lifecycle_profile in _PURGE_PROFILES and result.status == "offline_lock_busy":
            return 75  # No work admitted; new profile only. Legacy v2 stays fail-closed.
        if args.account_purge and binding.version == 2:
            return 0 if result.status == "done" else 1
        return 0 if result.status in {"disabled", "done", "stopped"} else 1
    except Exception:
        _emit(Report("unavailable"))
        return 1
    finally:
        try:
            if helper_pool is not None:
                helper_pool.close()
            if warm is not None:
                warm.close()
            if smoke is not None and smoke.unknown:
                try:
                    _emit(Report("recording_recovery_required"))
                finally:
                    smoke.park(args.slot_directory)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            logging.disable(old_logging)


if __name__ == "__main__":
    raise SystemExit(main())
