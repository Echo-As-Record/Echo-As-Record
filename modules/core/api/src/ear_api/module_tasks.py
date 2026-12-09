"""Authorize an installed module caller independently of its private transport."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic import SecretStr

from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls
from ear_api.dynamic_accounts import UNAVAILABLE, DynamicAccounts
from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog
from ear_api.upstream import GatewayError


class ModuleRuntime(Protocol):
    def module_ready(self, subject: str, credential: SecretStr, signer: SecretStr) -> bool: ...
    def policy_subject(self, logical: str) -> str: ...


class InactiveAccount(Exception):
    pass


class OperationDenied(Exception):
    pass


@dataclass(frozen=True, slots=True, repr=False)
class ModuleCaller:
    """Fixed by trusted configuration, never supplied in the operation payload."""

    subject: str
    module_id: str
    credential: SecretStr
    signer: SecretStr
    can_process: bool


@dataclass(frozen=True, slots=True, repr=False)
class ModuleTasks:
    controls_root: Path | None
    catalog: InstalledCatalog | None
    grants: tuple[str, ...]
    materials_root: Path | None
    prebound: frozenset[str]
    directory: AccountDirectory | None
    runtime: ModuleRuntime | None
    registry: DynamicAccounts | None

    @contextmanager
    def _admission(self, caller: ModuleCaller) -> Iterator[AccountModuleControls]:
        assert self.controls_root is not None and self.catalog is not None
        subject = caller.subject
        prebound = subject in self.prebound
        # Lock order: cache -> directory, never the reverse. Resolve the immutable
        # policy mapping before lifecycle admission. Task keys remain logical.
        policy_subject = subject
        if self.runtime is not None:
            if not prebound:
                if not self.runtime.module_ready(subject, caller.credential, caller.signer):
                    raise GatewayError(503, UNAVAILABLE)
                policy_subject = self.runtime.policy_subject(subject)
            else:
                assert self.registry is not None
                self.registry.view()
                if self.registry.denied(caller.credential) or self.registry.denied(caller.signer):
                    raise GatewayError(401, "unauthenticated")
        controls = AccountModuleControls(
            self.controls_root, policy_subject, self.catalog, managed_grants=self.grants
        )
        lifecycle = (
            self.directory.module_admission(
                subject, caller.credential, caller.signer, prebound=prebound
            )
            if self.directory is not None
            else nullcontext(True)
        )
        with lifecycle as active:
            if not active:
                raise InactiveAccount
            yield controls

    def execute(
        self,
        caller: ModuleCaller,
        action: str,
        raw: bytes,
        *,
        limit: int,
        verify_ticket: Callable[[dict], dict],
    ) -> tuple[int, dict]:
        """Hold lifecycle admission over the operation and policy over any new claim."""
        subject, module_id = caller.subject, caller.module_id
        with self._admission(caller) as controls:
            if action == "permit":
                return 200, {
                    "subject": subject,
                    "module_id": module_id,
                    "enabled": controls.snapshot().enabled(module_id),
                }
            if not caller.can_process:
                raise OperationDenied
            if action == "settings":
                with controls.admission() as policy:
                    if not policy.enabled(module_id):
                        raise OperationDenied
                    return 200, controls.task_parameters(module_id, policy)
            assert self.catalog is not None
            item = self.catalog.get(module_id)
            if (
                action not in {"claim", "complete"}
                or item is None
                or item.manifest.metadata.category != "preprocessing"
            ):
                raise OperationDenied
            if self.materials_root is None:
                raise GatewayError(404, "not_found")
            from ear_module_sdk.module_contract import Preprocessing

            from ear_api.managed_material_http import task_operation

            body = load_json_object(raw, max_bytes=limit, authority=False)
            if action == "complete":
                # An exact late ACK may settle in-flight work after a module is
                # paused, never after account/credential revocation. No new claim.
                return task_operation(self.materials_root, subject, module_id, action, body)
            with controls.admission() as policy:
                if not policy.enabled(module_id):
                    raise OperationDenied
                claim = verify_ticket(body)
                parameters = controls.task_parameters(module_id, policy)
                contract = item.manifest.contract
                status, data = task_operation(
                    self.materials_root,
                    subject,
                    module_id,
                    action,
                    claim,
                    contract=contract if isinstance(contract, Preprocessing) else None,
                )
                if status == 200 and isinstance(data.get("job"), dict):
                    data["job"]["settings"] = parameters
                return status, data
