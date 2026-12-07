"""One non-login physical lane, maintained only by the runtime's inventory owner.

Reservation and publication use the stock pending→ready path, including mapped UID
layout/worker/Gateway and role checks. A prepared *unassigned* lane is not in the
work snapshot. A grant is a short, boot-bound lease for an immutable descriptor,
not a generic 'ready' bit; the HTTP boundary independently proves the live Storage.
No registry reads across UIDs on the host. Nothing in this module authenticates or
issues login credentials, selects modules, consumes a queue, or calls any model.
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from time import monotonic

from mapped_lane_layout import verify_blank_files
from provision_accounts import (
    Lane,
    Plan,
    UnknownOutcome,
    VerifiedLane,
    _dto,
    _encode,
    _file,
    read_document,
)
from provision_local import _standby_resources

# Silence during a long admitted job can let an offer expire. This is intentional:
# never substitute a cached lease or introduce another registry/owner writer.
TTL = 180
RENEW = 45


class StandbySlot:
    def __init__(self, *, fresh_attribution=None):
        self.fresh_attribution = fresh_attribution
        self.next_check = 0.0
        self.offered = None

    def reserve(self, inventory, directory, stop):
        if stop.is_set() or monotonic() < self.next_check:
            return None
        current = directory.standby_slot()
        if current is None:
            self.offered = None
            # Do not displace an actual cold pending signup at the last slot.
            if directory.pending_initializations():
                return None
            control = inventory.managed_runtime_resources_directory
            if len(list(control.iterdir())) >= inventory.max_lanes:
                self.next_check = monotonic() + RENEW
                return None
            return directory.reserve_slot()
        if current[1] == "blocked":
            self.next_check = monotonic() + RENEW
        return current[0]

    def revoke(self, directory):
        if self.offered is not None:
            directory.withdraw_slot_offer(self.offered)
            self.offered = None

    def renew(self, inventory, directory, backend, subject, stop, *, layout=None):
        if not subject or stop.is_set() or monotonic() < self.next_check:
            return None
        if directory.standby_slot() != (subject, "prepared"):
            return None
        self.next_check = monotonic() + 3

        def check():
            if stop.is_set() or directory.standby_slot() != (subject, "prepared"):
                raise UnknownOutcome("blank lane no longer available")

        try:
            root = inventory.managed_runtime_resources_directory / subject
            lane = Lane(Plan.model_validate(read_document(root / "plan.json")), root)
            if lane.plan.fresh_attribution != self.fresh_attribution:
                raise UnknownOutcome("blank lane attribution profile differs")
            if lane.plan.subject != subject or not subject.startswith("earslot_"):
                raise UnknownOutcome("unexpected blank lane")

            # Expensive stock verification uses ordinary lifecycle reads (physical
            # ready), not one offer query per syscall. The separate atomic offer
            # CAS cannot assign a claimed or blocked slot after the verification.
            def guard():
                if stop.is_set() or directory.runtime_status(subject) != ("active", "ready"):
                    raise UnknownOutcome("standby lifecycle changed")

            check()
            if layout is None:
                verified = backend.resume(lane, guard)
                verify_blank_files(root, mapped=False)
                api_lane = lane
            else:
                layout.verify_blank(lane.plan)
                backend.verify_ready(lane, guard)
                # verify_ready checked this token in the real publication, HTTP,
                # role policies, UDS and post-start Gateway journal/owner proof.
                api_lane = replace(lane, root=Path("/ear-c32/resources") / subject)
                credential = read_document(root / "identities/api_user.json")
                if credential is None:
                    raise UnknownOutcome("missing blank service identity")
                verified = VerifiedLane(credential["token"])
            _, identities, _ = _standby_resources(inventory, lane, guard)
            if lane.plan.fresh_attribution is not None:
                from provision_local import verify_blank_attribution

                verify_blank_attribution(lane, identities)
            if identities["api_user"]["token"] != verified.storage_token:
                raise UnknownOutcome("blank Storage identity changed")
            raw = _encode(_dto(api_lane, inventory, verified))
            if layout is None:
                file = _file(inventory.managed_runtime_directory / (subject + ".json"))
                with file.locked(write=False) as fd:
                    if file.read(fd) != raw:
                        raise UnknownOutcome("blank publication changed")
            check()
            digest = hashlib.sha256(raw).hexdigest()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            if not directory.offer_slot(subject, digest, ttl_seconds=TTL, boot_id=boot):
                return None  # claimed/withdrawn concurrently, no replacement claim
            self.next_check = monotonic() + RENEW
            self.offered = subject
            return "offered"
        except Exception:
            # Best effort immediate unpublish, with TTL as a crash/transport fence.
            # Never destroy the slot and never recreate DB/Gateway on read failure.
            directory.withdraw_slot_offer(subject)
            self.offered = None
            return "unavailable"
