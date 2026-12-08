"""Rootless Octopus-only NATS retirement. No prune, volume rm or rm -f.

The stock broker has exactly two host binds; its data is removed later with
its proven control tree. Do not adopt a named volume or remove a shared net.
The operator/scheduler must exclusively own topology changes during the pass.
"""

from __future__ import annotations

import json
from pathlib import Path

import provision_local as local
from ear_api.interaction_paths import _mounts
from provision_accounts import UnknownOutcome, read_document


def _require(ok):
    if not ok:
        raise UnknownOutcome("fresh broker ownership or drain not proven")


def _overlaps(left, right):
    left, right = Path(left), Path(right)

    def overlaps(a, b):
        return a == b or a in b.parents or b in a.parents

    # A distinct path on a bind mount can still expose the same physical files.
    mounts = _mounts().values()

    def coordinate(path):
        matches = [m for m in mounts if path.is_relative_to(m.point)]
        longest = max(len(m.point.parts) for m in matches)
        choices = [
            (m.device, m.root / path.relative_to(m.point))
            for m in matches
            if len(m.point.parts) == longest
        ]
        _require(len(set(choices)) == 1)
        return choices[0]

    a, x = coordinate(left)
    b, y = coordinate(right)
    return (
        overlaps(left, right)
        or (a == b and overlaps(x, y))
        or any(
            m.point.is_relative_to(left) and m.device == b and overlaps(m.root, y) for m in mounts
        )
    )


class FreshBroker:
    def __init__(self, inventory, *, target=None):
        self.inventory = inventory
        self.selected = target

    def _target(self):
        _require(self.inventory.nats_docker_mode == "octopus-rootless")
        if self.selected is not None:
            _require(self.selected.fresh and self.selected.mode == self.inventory.nats_docker_mode)
            local._check_octopus_target(self.selected)
            return self.selected
        return local._broker_target(self.inventory.nats_docker_mode)

    @staticmethod
    def _run(target, *args):
        result = local._docker(*args, target=target)
        _require(result.returncode == 0)
        return result.stdout

    def _exclusive(self, target, lane, cid, nid):
        name, network_name = local._octopus_names(lane)
        ids = self._run(target, "ps", "-aq", "--no-trunc").splitlines()
        _require(all(local._resource_id(i) == i for i in ids))
        # Project only mounting/routing ownership, not another account's config,
        # environment, command, secrets or logs. Stopped containers count too.
        fmt = (
            "{{json .Id}}\n{{json .Mounts}}\n{{json .HostConfig.NetworkMode}}\n"
            '{{json .NetworkSettings.Networks}}\n{{json (index .Config.Labels "ear.c32.claim")}}'
        )
        for peer in ids:
            if peer == cid:
                continue
            chunks = self._run(target, "container", "inspect", "--format", fmt, peer).splitlines()
            actual, mounts, mode, networks, claim = map(json.loads, chunks)
            _require(actual == peer and claim != lane.plan.claim)
            _require(mode not in {nid, network_name, "container:" + cid, "container:" + name})
            _require(
                network_name not in (networks or {})
                and all(v.get("NetworkID") != nid for v in (networks or {}).values())
            )
            for m in mounts or []:
                source = m.get("Source")
                if not source and m.get("Type") == "tmpfs":
                    continue
                _require(isinstance(source, str) and Path(source).is_absolute())
                _require(not _overlaps(Path(source).resolve(), lane.root))
        # The C32 installation has no dedicated named broker volume. A local
        # volume can be an alternative bind of the same directory even while
        # detached, so fail closed on those references and opaque drivers.
        volumes = self._run(target, "volume", "ls", "-q").splitlines()
        for volume in volumes:
            fmt = "{{json .Driver}}\n{{json .Options}}\n{{json .Labels}}\n{{json .Mountpoint}}"
            driver, options, labels, mountpoint = map(
                json.loads,
                self._run(target, "volume", "inspect", "--format", fmt, volume).splitlines(),
            )
            _require(
                driver == "local"
                and (labels or {}).get(local._LABEL) != lane.plan.claim
                and not _overlaps(Path(mountpoint).resolve(), lane.root)
            )
            if options:
                dev = options.get("device")
                _require(
                    isinstance(dev, str)
                    and Path(dev).is_absolute()
                    and not _overlaps(Path(dev).resolve(), lane.root)
                )

    def _state(self, target, lane, proof):
        cid, nid = proof["container"], proof["network"]
        _require(local._resource_id(cid) == cid and local._resource_id(nid) == nid)
        name, net = local._octopus_names(lane)
        current = local._inspect(cid, target=target)
        named = local._inspect(name, target=target)
        _require((named and named["Id"]) == (current and cid))
        network = local._inspect_network(nid, target)
        named_network = local._inspect_network(net, target)
        _require((named_network and named_network["Id"]) == (network and nid))
        self._exclusive(target, lane, cid, nid)
        if current is not None:
            _require(network is not None)
            local._verify_broker_container(
                current,
                self.inventory,
                lane,
                target,
                {"container_id": cid},
                octopus=(name, net, nid),
            )
            _require(len(current["Mounts"]) == 2)
        if network is not None:
            local._verify_octopus_network(target, lane, net, nid, current)
        return current, network

    def capture(self, lane):
        target = self._target()
        container = read_document(lane.root / "broker.json")
        network = read_document(lane.root / "nats/network.json")
        _require(
            container is not None
            and set(container) == {"container_id"}
            and container == read_document(lane.root / "nats/container.json")
        )
        if container is None or network is None or set(network) != {"network_id"}:
            raise UnknownOutcome("missing broker ownership receipt")
        proof = {
            "container": container["container_id"],
            "network": network["network_id"],
            "socket": list(target.socket_identity or ()),
        }
        current, net = self._state(target, lane, proof)
        _require(current is not None and net is not None)
        return proof

    def remove(self, lane, proof, guard):
        target = self._target()
        _require(list(target.socket_identity or ()) == proof["socket"])
        guard()
        current, _ = self._state(target, lane, proof)
        if current is not None and current["State"]["Running"]:
            # Deliver TERM once to the exact ID, never escalate to SIGKILL.
            guard()
            self._run(target, "stop", "--timeout=-1", proof["container"])
            current, _ = self._state(target, lane, proof)
        if current is not None:
            _require(
                current["State"]["Status"] == "exited"
                and not current["State"]["OOMKilled"]
                and current["State"]["ExitCode"] == 0
            )
            guard()
            self._run(target, "rm", proof["container"])
        current, network = self._state(target, lane, proof)
        _require(current is None)
        if network is not None:
            guard()
            self._run(target, "network", "rm", proof["network"])
        _require(self._state(target, lane, proof) == (None, None))

    def absent(self, lane, proof):
        target = self._target()
        _require(list(target.socket_identity or ()) == proof["socket"])
        return self._state(target, lane, proof) == (None, None)
