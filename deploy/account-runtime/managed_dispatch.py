#!/usr/bin/env python3
"""Trusted C32 host runner: one fair recording pass and one extraction tick per ready lane.

Only run with the provisioner's private inventory on Linux, under the same owner.
No per-user input, queue migration, service management, or startup recovery. Keep
one dedicated recording slot for this inventory. Do not run a stock worker against
the same lanes or shared recording execution resource in parallel.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from itertools import islice
from pathlib import Path
from threading import Event

from ear_api.account_directory import AccountDirectory
from ear_api.config import Settings as ApiSettings
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from fair_slot import FairSlot, SlotBusy
from provision_accounts import HostConfig, HostInventory, Lane, Plan, read_document
from recording_slot import NativeSettings, Result, RuntimeLane, dispatch

# A direct script invocation starts with only this directory on sys.path. Load
# the repository's stock host worker, not a user-selected implementation.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from tools import mvp_worker
finally:
    sys.path.pop(0)

_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_RECORDING_OK = {"published", "claimed", "idle", "disabled", "refused", "no_enabled_lane"}
_READY = ("active", "ready")


@dataclass(frozen=True)
class DispatchReport:
    status: str
    recording: Result | None = None
    extraction: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, repr=False)
class _ReadyLane:
    lane: Lane
    extraction: mvp_worker.Settings
    recording_token: str


def _slot(inventory: HostInventory, directory: Path) -> FairSlot:
    inventory.check_paths()
    if directory.parent != inventory.managed_runtime_resources_directory.parent:
        raise ValueError("recording slot must be a sibling of the resources root")
    require_private_settings_root(directory)
    require_disjoint_settings(
        (),
        None,
        (
            inventory.account_directory_file.parent,
            inventory.managed_runtime_directory,
            inventory.managed_runtime_resources_directory,
            inventory.policy_root,
            directory,
        ),
        (),
    )
    return FairSlot(directory, ())


def initialize_slot(inventory: HostInventory, slot_directory: Path) -> None:
    """Initialize a precreated private sibling exactly once, never as recovery."""
    _slot(inventory, slot_directory).initialize()


def _document(path: Path) -> dict:
    doc = read_document(path)
    if doc is None:
        raise ValueError("missing managed lane file")
    return doc


def _token(lane: Lane, role: str) -> str:
    root = lane.root / "identities"
    intent = _document(root / (role + ".intent.json"))
    if intent != {"version": 1, "claim": lane.plan.claim, "identity": role}:
        raise ValueError("managed identity intent mismatch")
    token = _document(root / (role + ".json")).get("token")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise ValueError("invalid managed identity receipt")
    return token


def _ready_lanes(inventory: HostInventory, directory: AccountDirectory) -> dict[str, _ReadyLane]:
    resources = inventory.managed_runtime_resources_directory
    roots = sorted(islice(resources.iterdir(), inventory.max_lanes + 1))
    if len(roots) > inventory.max_lanes:
        raise ValueError("managed lane capacity exceeded")
    known_ports = {int(inventory.public_origin.rsplit(":", 1)[1])}
    known_claims: set[str] = set()
    known_tokens: set[str] = set()
    result = {}
    fingerprint = inventory.fingerprint()
    for root in roots:
        subject = root.name
        if not _SUBJECT.fullmatch(subject):
            raise ValueError("invalid managed lane subject")
        if directory.runtime_status(subject) != _READY:
            continue  # Includes published-before-ready and retained retired lanes.
        require_private_settings_root(root)
        plan = Plan.model_validate(_document(root / "plan.json"))
        if plan.subject != subject or plan.fingerprint != fingerprint:
            raise ValueError("managed plan binding mismatch")
        lane = Lane(plan, root)
        doc = _document(inventory.managed_runtime_directory / (subject + ".json"))
        if (
            doc.keys() != {"version", "account", "model_profile_file"}
            or type(doc["version"]) is not int
            or doc["version"] != 1
            or doc["model_profile_file"] != str(lane.profile_file)
        ):
            raise ValueError("managed publication mismatch")
        account = ApiSettings.model_validate(doc["account"])
        api, recording, extraction = (
            _token(lane, name) for name in ("api_user", "recording", "extraction")
        )
        (binding,) = account.bindings
        if (
            account.public_origin != inventory.public_origin
            or account.storage_url != plan.storage_url
            or account.recording_intake_root != root / "spool"
            or account.recording_intake_owner != subject
            or binding.subject != subject
            or binding.role != "user"
            or binding.token is None
            or binding.token.get_secret_value() != plan.binding_token
            or binding.storage_token.get_secret_value() != api
        ):
            raise ValueError("managed API binding mismatch")
        cfg = mvp_worker.load_config(str(root / "extraction.json"))
        if (
            cfg.module != "extraction"
            or cfg.storage_url != plan.storage_url
            or cfg.gateway_url != plan.gateway_url
            or cfg.state_dir != str(root / "extraction-state")
            or cfg.journal_namespace != subject
            or cfg.storage_token.get_secret_value() != extraction
            or cfg.schedule is not None
        ):
            raise ValueError("managed extraction binding mismatch")
        ports = {plan.storage_port, plan.gateway_port, plan.nats_port}
        tokens = {api, recording, extraction, plan.binding_token}
        if (
            len(ports) != 3
            or len(tokens) != 4
            or ports & known_ports
            or tokens & known_tokens
            or plan.claim in known_claims
        ):
            raise ValueError("managed lane binding is not distinct")
        known_ports.update(ports)
        known_tokens.update(tokens)
        known_claims.add(plan.claim)
        result[subject] = _ReadyLane(lane, cfg, recording)
    return result


def dispatch_once(
    config: HostConfig, *, slot_directory: Path, stop: Event | None = None
) -> DispatchReport:
    """Discover managed lanes and run bounded stock work; reports contain no secrets.

    Recording's persistent claim is independent from extraction. Its unknown
    outcome blocks new recording grants, not independent extraction. This mode
    does not promise an upper bound on elapsed time or cancel admitted work.
    """
    if not config.enabled:
        return DispatchReport("disabled")
    stop = Event() if stop is None else stop
    if stop.is_set():
        return DispatchReport("stopped")
    inventory = config.inventory
    if sys.platform != "linux" or inventory is None:
        return DispatchReport("unavailable")
    try:
        _slot(inventory, slot_directory)
        directory = AccountDirectory(inventory.account_directory_file)
        lanes = _ready_lanes(inventory, directory)
    except Exception:
        return DispatchReport("unavailable")

    def validate_recording(subject: str, projection: RuntimeLane, native: NativeSettings) -> None:
        managed = lanes[subject]
        fixed = inventory.recording
        if (
            projection._policy_root != inventory.policy_root
            or native.storage_url != managed.lane.plan.storage_url
            or native.storage_token != managed.recording_token
            or native.version != fixed.adapter_version
            or native.command != fixed.launcher_argv
            or native.ffmpeg != fixed.ffmpeg_path
            or native.ffprobe != fixed.ffprobe_path
            or native.offline_sockets is not None  # Not provisioned by this host inventory.
        ):
            raise ValueError("managed recording binding mismatch")

    try:
        recording = dispatch(
            inventory.managed_runtime_resources_directory,
            stopping=stop.is_set,
            candidates=tuple(lanes),
            slot_directory=slot_directory,
            admission=directory.runtime_admission,
            validate_lane=validate_recording,
        )
    except Exception:
        recording = Result("unavailable")

    def extract(subject: str, lane: _ReadyLane) -> str:
        def admit() -> bool:
            with directory.runtime_admission(subject) as allowed:
                # The successful decision here, while locked, is the admission
                # point for this one remote poll or process. Neither HTTP nor the
                # model runs under the lock. Later work needs a fresh decision.
                return allowed and not stop.is_set()

        try:
            return (
                "tick"
                if mvp_worker.run_extraction_tick(lane.extraction, stop, admit=admit)
                else "not_admitted"
            )
        except Exception:
            return "unavailable"

    outcomes = {}
    for subject, lane in lanes.items():
        if stop.is_set():
            break
        outcomes[subject] = extract(subject, lane)
    if stop.is_set():
        status = "stopped"
    elif recording.status not in _RECORDING_OK or "unavailable" in outcomes.values():
        status = "degraded"
    else:
        status = "done"
    return DispatchReport(status, recording, outcomes)


def main(argv: list[str] | None = None) -> int:
    parser = mvp_worker.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--slot-directory", type=Path, required=True)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--once", action="store_true")
    actions.add_argument("--init", action="store_true")
    actions.add_argument("--pending", action="store_true")
    actions.add_argument("--resolve", metavar="RECONCILED_TOKEN")
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if sys.platform != "linux":
            raise ValueError("Linux required")
        args = parser.parse_args(argv)
        config = HostConfig.model_validate(_document(args.config))
        if not config.enabled:
            report = DispatchReport("disabled")
        elif args.once:
            stop = Event()
            with mvp_worker.stopping(stop):
                report = dispatch_once(config, slot_directory=args.slot_directory, stop=stop)
        elif config.inventory is None:
            raise ValueError("missing inventory")
        elif args.init:
            initialize_slot(config.inventory, args.slot_directory)
            report = DispatchReport("initialized")
        else:
            slot = _slot(config.inventory, args.slot_directory)
            if args.pending:
                claim = slot.pending()
                report = (
                    DispatchReport("clear")
                    if claim is None
                    else DispatchReport("slot_held", Result("slot_held", claim.lane, claim.token))
                )
            else:
                slot.resolve(args.resolve)
                report = DispatchReport("resolved")
    except SlotBusy:
        report = DispatchReport("slot_busy")
    except Exception:
        report = DispatchReport("unavailable")
    finally:
        logging.disable(previous)
    print(json.dumps(asdict(report), sort_keys=True))
    return 0 if report.status in {"disabled", "done", "initialized", "clear", "resolved"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
