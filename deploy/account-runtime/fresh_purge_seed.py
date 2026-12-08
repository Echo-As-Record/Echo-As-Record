"""Remove precisely one consumed standby-DB assignment, never the shared reserve."""

from __future__ import annotations

import os
import re
import stat

from ear_api.interaction_paths import _directory, _mount_id, require_private_settings_root
from provision_accounts import UnknownOutcome, _locked, _standby_pool, read_document
from standby_db import verify_seed


def _require(ok):
    if not ok:
        raise UnknownOutcome("standby DB assignment identity differs")


def _pin(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _require(not stat.S_ISLNK(info.st_mode))
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid]


class FreshSeed:
    def __init__(self, inventory):
        self.control = inventory.managed_runtime_resources_directory
        self.pool = _standby_pool(self.control)

    def _match(self, lane):
        subject, claim = lane.plan.subject, lane.plan.claim
        if _pin(self.pool) is None:
            return None
        require_private_settings_root(self.pool)
        for folder in ("available", "building"):
            path = self.pool / folder
            if _pin(path) is not None:
                require_private_settings_root(path)
                reserve = read_document(path / "standby-db.json")
                _require(reserve is not None and reserve.get("claim") != claim)
                prior = read_document(path / "plan.json")
                _require(
                    prior is None
                    or (prior.get("subject") != subject and prior.get("claim") != claim)
                )
        claims = self.pool / "claims"
        if _pin(claims) is None:
            return None
        require_private_settings_root(claims)
        current = None
        for path in claims.iterdir():
            _require(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}\.json", path.name))
            raw = read_document(path)
            if raw is None or raw.get("subject") != path.stem:
                raise UnknownOutcome("invalid standby DB assignment")
            if path.stem != subject:
                _require(raw["claim"] != claim)
            else:
                _require(
                    raw
                    == {
                        "version": 1,
                        "subject": subject,
                        "fingerprint": lane.plan.fingerprint,
                        "claim": claim,
                    }
                )
                current = [_pin(self.pool), _pin(claims), _pin(path)]
        return current

    def capture(self, lane):
        saved = self._match(lane)
        if lane.plan.standby_database:
            verify_seed(lane)
            _require(saved is not None)
        else:
            _require(saved is None and _pin(lane.root / "standby-db.json") is None)
        return {"claim_receipt": saved}

    def remove(self, lane, proof, guard):
        guard()
        expected = proof["claim_receipt"]
        current = self._match(lane)
        if current is None:
            return
        _require(current == expected)
        claims = self.pool / "claims"
        with _locked(self.pool), _directory(claims, trusted_parents=True) as parent:
            guard()
            _require(self._match(lane) == expected)
            name = lane.plan.subject + ".json"
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            try:
                info = os.fstat(fd)
                _require(
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.geteuid()
                    and info.st_nlink == 1
                    and _mount_id(parent) == _mount_id(fd)
                )
                _require([info.st_dev, info.st_ino, info.st_mode, info.st_uid] == expected[2])
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(fd)

    def absent(self, lane, proof):
        if proof["claim_receipt"] is not None:
            _require([_pin(self.pool), _pin(self.pool / "claims")] == proof["claim_receipt"][:2])
            with _directory(self.pool / "claims", trusted_parents=True) as fd:
                os.fsync(fd)
        return self._match(lane) is None
