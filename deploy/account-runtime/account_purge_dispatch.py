"""Dispatch at most one explicitly confirmed purge under the resident host owner.

The API records intent; this host does not select an account to delete. Deployed
adapters verify their own resource ownership and postconditions. A changed binding,
unknown effect, or failed CAS is not evidence that a purge has completed.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ear_api.interaction_paths import _directory, require_private_settings_root
from provision_accounts import _mapped_fingerprint
from purge_progress import PurgeInProgress


class PurgeViewChanged(RuntimeError):
    pass


# Only this fixed program can be invoked. It returns no config, paths, tokens or
# material. The container identity, config, process and bind identities are
# attested on both sides; stdin/argv cannot supply executable or filesystem paths.
_DEVICE_CALL = """
import json, os, sys
from pathlib import Path
from ear_api.cli import _load_config
from ear_api.multiuser import MultiuserSettings
from ear_api.device_purge import request_from_api
config=MultiuserSettings.model_validate(_load_config('/ear-c32/api-config/api.json'))
if not (config.managed_accounts_only and not config.accounts
        and config.managed_materials_directory is None and not config.managed_module_callers
        and not config.managed_module_grants and not config.interaction_roots
        and not config.account_model_profile_files
        and config.managed_runtime_resources_directory==Path('/ear-c32/resources')
        and os.getenv('EAR_API_ACCOUNT_PURGE') == '1'
        and not os.getenv('EAR_API_DEVICE_EXCHANGE_CONFIG')):
    raise RuntimeError('unverified account resources')
subject, physical, revision, action, proof, generation, profile = sys.argv[1:]
if generation:
    from ear_api.device_never import genesis
    obj = json.loads(genesis(admitted=True))
    if obj["generation"] != generation or obj["profile"] != profile:
        raise RuntimeError('device generation changed')
elif (os.getenv('EAR_API_LIFECYCLE_PROFILE')
      or os.path.lexists('/ear-c32/api-config/device-never.json')):
    raise RuntimeError('missing device generation pin')
reply=request_from_api(subject,physical,int(revision),action,proof or None)
print(json.dumps(reply,separators=(',',':')))
"""


class DeviceResources:
    """RPC to the pinned API→EarLink socket using only the current purge ticket."""

    def __init__(self, view, subject, physical, revision):
        self.view, self.subject, self.physical, self.revision = view, subject, physical, revision

    def _call(self, action, proof=None):
        self.view()
        binding = self.view.binding
        managed = getattr(binding, "lifecycle_profile", None) == "account-purge-earlink-v1"
        from v2_purge_scope import worker_scope

        before = worker_scope(self.view) if managed else None
        result = self.view._docker(
            "exec",
            "--user",
            "10001:10001",
            binding.api_container_id,
            binding.api_python,
            "-I",
            "-B",
            "-c",
            _DEVICE_CALL,
            self.subject,
            self.physical,
            str(self.revision),
            action,
            proof or "",
            getattr(binding, "device_purge_generation", None)
            or getattr(binding, "device_never_generation", None)
            or "",
            getattr(binding, "lifecycle_profile", None) or "",
        )
        if result.returncode or len(result.stdout) > 256:
            raise PurgeViewChanged("device cleanup not verified")
        reply = json.loads(result.stdout)
        self.view()
        if managed and worker_scope(self.view) != before:
            raise PurgeViewChanged("device worker changed during cleanup")
        return reply

    def capture(self, lane):
        reply = self._call("capture")
        if (
            type(reply) is not dict
            or reply.keys() != {"proof"}
            or type(reply["proof"]) is not str
            or not re.fullmatch("[0-9a-f]{64}", reply["proof"])
        ):
            raise PurgeViewChanged("device ownership not verified")
        return reply

    def remove(self, lane, proof, guard):
        guard()
        reply = self._call("remove", proof["proof"])
        if type(reply) is not dict or reply.keys() != {"removed"} or reply["removed"] is not True:
            raise PurgeViewChanged("device removal not verified")
        guard()

    def absent(self, lane, proof):
        reply = self._call("absent", proof["proof"])
        return type(reply) is dict and reply.keys() == {"absent"} and reply["absent"] is True

    def remove_uninitialized(self, subject, guard):
        if subject != self.subject or self.physical != self.subject:
            raise PurgeViewChanged("unexpected uninitialized device target")
        self.remove(None, self.capture(None), guard)

    def uninitialized_absent(self, subject):
        return subject == self.subject == self.physical and self.absent(None, self.capture(None))


def journal_root(control: Path) -> Path:
    parent = control.parent
    require_private_settings_root(parent)
    name = "." + control.name + "-purge-v1"
    with _directory(parent) as fd:
        try:
            os.mkdir(name, 0o700, dir_fd=fd)
        except FileExistsError:
            pass
        else:
            os.fsync(fd)
    path = parent / name
    require_private_settings_root(path)
    return path


def dispatch(runtime, inventory, mapped, fingerprint, stop, *, execute, held=None):
    """Called inside Runtime.run's sole owner session, never from user HTTP."""
    directory = mapped.directory
    ticket = directory.next_pending_purge()
    if ticket is None or stop.is_set():
        return "idle"
    logical, physical, revision = ticket

    def check_view():
        if held is not None:
            held()
        if stop.is_set() or runtime.smoke.unknown:
            raise PurgeViewChanged("host stopping or recording outcome unknown")
        mapped.check_launches(inventory)
        if (
            mapped.existing is not None
            or mapped.reserved_subjects()
            or runtime.config.module_extensions is not None
            or inventory.materials_policy_file is not None
        ):
            raise PurgeViewChanged("unverified additional account resources")
        if _mapped_fingerprint(inventory, mapped.layout.resource_root) != fingerprint:
            raise PurgeViewChanged("host roots changed")
        state = directory.purge_initialization(logical, physical, revision)
        if state is None:
            raise PurgeViewChanged("purge intent changed")
        return state

    try:
        initialization = check_view()

        def guard():
            if check_view() != initialization:
                raise PurgeViewChanged("initialization evidence changed")

        execute(ticket, guard, initialization)
        guard()
        success = True
    except PurgeInProgress:
        return "pending"  # Keep the exact ticket and its pinned in-flight operation.
    except Exception:
        # Never resubmit an unknown successful final CAS as a failure. This handler
        # covers only preflight/execution. An error in finish_purge is propagated.
        if stop.is_set():
            return "stopped"
        success = False
    if not directory.finish_purge(
        logical, physical=physical, expected_revision=revision, success=success
    ):
        return "changed"
    return "completed" if success else "failed"
