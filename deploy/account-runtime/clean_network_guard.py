"""Legacy clean gate and explicit fresh-generation admission from host lane plans.

No commands, ranges, providers or credentials are accepted from the API. The
fixed root-owned controller verifies the live rules, boot proof and listeners.
Non-fresh installations outside the historic clean path keep their old behavior.
"""

import hashlib
import subprocess
from pathlib import Path

from ear_api.interaction_paths import require_private_settings_root
from provision_accounts import Lane, Plan, UnknownOutcome, _require_control_lane, read_document

ROOT = Path("/home/aytony/ear-c32-clean/host/lanes")
CONTROL = "/var/lib/ear-c32-clean-network/control.py"


FRESH_CONTROL = "/usr/local/libexec/ear-fresh-network"


def _claim_chunks(lanes):
    chunks, current, size = [], [], 0
    for lane in sorted(lanes):
        if current and size + len(lane) + 1 > 32768:
            chunks.append(",".join(current))
            current, size = [], 0
        current.append(lane)
        size += len(lane) + 1
    return [*chunks, ",".join(current) or "-"]


def guard(
    resources: Path, *, register: bool = False, fresh: bool = False, retired: Lane | None = None
) -> None:
    # The caller supplies the attested installation mode, not an optional marker
    # in an operator-writable directory. Missing controller/profile never means OK.
    if retired is not None and (not fresh or register):
        raise UnknownOutcome("invalid fresh retirement")
    if fresh and resources == ROOT:
        raise UnknownOutcome("v2 network guard refuses historical clean path")
    if resources != ROOT and not fresh:
        return
    try:
        require_private_settings_root(resources)
        storage, gateway, occupied, lanes = [], [], set(), []
        for root in sorted(resources.iterdir()):
            require_private_settings_root(root)
            raw = read_document(root / "plan.json")
            if raw is None:
                # A crash before plan publication is only safe if still empty.
                if any(root.iterdir()):
                    raise ValueError
                continue
            plan = Plan.model_validate(raw)
            if plan.subject != root.name:
                raise ValueError
            _require_control_lane(Lane(plan, root))
            ports = {plan.storage_port, plan.gateway_port, plan.nats_port}
            if len(ports) != 3 or occupied & ports:
                raise ValueError
            occupied.update(ports)
            storage.append(plan.storage_port)
            gateway.append(plan.gateway_port)
            lanes.append(f"{plan.claim}:{plan.storage_port}:{plan.gateway_port}:{plan.nats_port}")
        args = [
            "--storage",
            ",".join(map(str, sorted(storage))),
            "--gateway",
            ",".join(map(str, sorted(gateway))),
        ]
        control = CONTROL
        if fresh and resources != ROOT:
            if resources.resolve(strict=True) != resources:
                raise ValueError
            st, exe = resources.stat(), Path("/proc/self/exe").stat()
            site = hashlib.sha256(
                f"{resources}:{st.st_dev}:{st.st_ino}:{exe.st_dev}:{exe.st_ino}".encode()
            ).hexdigest()
            control = FRESH_CONTROL
            args = [site, *_claim_chunks(lanes)]

        def invoke(action, projection):
            return subprocess.run(
                ["/usr/bin/sudo", "-n", control, action, *projection],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd="/",
                env={},
                close_fds=True,
                timeout=30,
                check=False,
            ).returncode

        if retired is not None:
            r = retired.plan
            if (
                retired.root != resources / r.subject
                or {r.storage_port, r.gateway_port, r.nats_port} & occupied
            ):
                raise ValueError
            try:
                retired.root.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError
            if any(row.split(":", 1)[0] == r.claim for row in lanes):
                raise ValueError
            if invoke("gate", args) == 0:
                return  # An earlier authenticated shrink already landed.
            before = [*lanes, f"{r.claim}:{r.storage_port}:{r.gateway_port}:{r.nats_port}"]
            if invoke("gate", [args[0], *_claim_chunks(before)]):
                raise ValueError  # Never repair a different or unaccounted-for set.
            register = True
        for action in ("set-local", "gate") if register else ("gate",):
            if invoke(action, args):
                raise ValueError
    except Exception:
        raise UnknownOutcome("clean network guard unavailable") from None
