"""Fixed clean deployment gate; only host plans supply exact local endpoints.

No commands, ranges, providers or credentials are accepted from the API. The
root-owned controller remains the authority for live rules, current-boot tests,
forbidden ports and clean listener ownership. Other installations are unchanged.
"""

import subprocess
from pathlib import Path

from ear_api.interaction_paths import require_private_settings_root
from provision_accounts import Lane, Plan, UnknownOutcome, _require_control_lane, read_document

ROOT = Path("/home/aytony/ear-c32-clean/host/lanes")
CONTROL = "/var/lib/ear-c32-clean-network/control.py"


def guard(resources: Path, *, register: bool = False) -> None:
    if resources != ROOT:
        return
    try:
        require_private_settings_root(resources)
        storage, gateway, occupied = [], [], set()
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
        args = [
            "--storage",
            ",".join(map(str, sorted(storage))),
            "--gateway",
            ",".join(map(str, sorted(gateway))),
        ]
        for action in ("set-local", "gate") if register else ("gate",):
            result = subprocess.run(
                ["/usr/bin/sudo", "-n", CONTROL, action, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd="/",
                env={},
                close_fds=True,
                timeout=30,
                check=False,
            )
            if result.returncode:
                raise ValueError
    except Exception:
        raise UnknownOutcome("clean network guard unavailable") from None
