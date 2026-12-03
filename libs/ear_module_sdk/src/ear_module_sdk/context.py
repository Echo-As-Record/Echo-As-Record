"""Compose existing Ear clients without changing their authorization or delivery semantics."""

from __future__ import annotations

import re
from contextlib import ExitStack
from pathlib import Path
from types import TracebackType
from typing import Self

from ear_contracts.source_material import IDENTIFIER, KIND
from ear_llm_gateway.client import GatewayClient
from ear_materials import Inbox, Policy
from ear_storage_client.remote import RemoteStorageClient

from ear_module_sdk.interactions import ModuleInteractions
from ear_module_sdk.materials import MaterialConsumer, MaterialSender
from ear_module_sdk.runtime import publish_ready, validate_runtime_directory
from ear_module_sdk.worker import RemoteModuleWorker

# Storage's registered module namespace, distinct from the inbox target namespace.
_MODULE_ID = re.compile(r"[a-z][a-z0-9_]{0,54}")


class ModuleContext:
    """A deployment-bound identity with explicitly configured capability clients."""

    _module_id: str
    _storage: RemoteStorageClient | None
    _models: GatewayClient | None
    _material_sender: MaterialSender | None
    _material_consumer: MaterialConsumer | None
    _runtime_directory: Path | None
    _interactions: ModuleInteractions | None
    _tasks: RemoteModuleWorker | None
    _resources: ExitStack

    def __init__(self) -> None:
        raise TypeError("use ModuleContext.connect()")

    @classmethod
    def connect(
        cls,
        module_id: str,
        *,
        storage_url: str | None = None,
        storage_token: str | None = None,
        gateway_url: str | None = None,
        material_root: Path | None = None,
        material_source: str | None = None,
        material_policy: Policy | None = None,
        material_target: str | None = None,
        runtime_directory: Path | None = None,
        interaction_directory: Path | None = None,
        interaction_worker_url: str | None = None,
        interaction_worker_token: str | None = None,
        interaction_worker_host: str | None = None,
    ) -> Self:
        """Enable only configured capabilities; verify the module when connecting to Storage.

        The gateway uses the same explicit Storage token, as required by its auth
        protocol. An inbox root alone enables neither sending nor consumption.
        A runtime directory enables explicit reports; connecting does not report readiness.
        An interaction directory binds the SDK without initializing the store or starting a worker.
        The worker URL, token and presentation Host enable task-only HTTP handoff together.
        """
        if not isinstance(module_id, str) or _MODULE_ID.fullmatch(module_id) is None:
            raise ValueError("invalid module ID")
        if (storage_url is None) != (storage_token is None):
            raise ValueError("storage requires both a URL and a token")
        if gateway_url is not None and storage_token is None:
            raise ValueError("model gateway requires the module's Storage identity")
        if (material_source is None) != (material_policy is None):
            raise ValueError("material sending requires both a source and a policy")
        has_material_binding = material_source is not None or material_target is not None
        if (material_root is not None) != has_material_binding:
            raise ValueError("material capabilities require an inbox root and an explicit binding")
        if material_root is not None and not isinstance(material_root, Path):
            raise ValueError("material inbox root must be a Path")
        if material_source is not None and (
            not isinstance(material_source, str)
            or re.fullmatch(IDENTIFIER, material_source) is None
            or not isinstance(material_policy, Policy)
        ):
            raise ValueError("invalid material sender binding")
        if material_target is not None and (
            not isinstance(material_target, str) or re.fullmatch(KIND, material_target) is None
        ):
            raise ValueError("invalid material consumer target")

        has_remote_worker = any(
            value is not None
            for value in (interaction_worker_url, interaction_worker_token, interaction_worker_host)
        )
        if has_remote_worker and (
            interaction_worker_url is None
            or interaction_worker_token is None
            or interaction_worker_host is None
        ):
            raise ValueError("remote worker requires a URL, token and Host")

        if (
            storage_url is None
            and not has_material_binding
            and runtime_directory is None
            and interaction_directory is None
            and not has_remote_worker
        ):
            raise ValueError("at least one module capability must be configured")
        with ExitStack() as resources:
            tasks = None
            if (
                interaction_worker_url is not None
                and interaction_worker_token is not None
                and interaction_worker_host is not None
            ):
                tasks = RemoteModuleWorker(
                    interaction_worker_url, interaction_worker_token, interaction_worker_host
                )
                resources.callback(tasks.close)
            # The module expectation triggers GET /v1/identity, not a self-assertion.
            storage = (
                resources.enter_context(
                    RemoteStorageClient(storage_token, storage_url, module=module_id)
                )
                if storage_url is not None and storage_token is not None
                else None
            )
            if runtime_directory is not None:
                validate_runtime_directory(runtime_directory, module_id)
            models = (
                GatewayClient(gateway_url, storage_token)
                if gateway_url is not None and storage_token is not None
                else None
            )
            if models is not None:
                resources.callback(models.close)
            inbox = Inbox(material_root) if material_root is not None else None
            sender = (
                MaterialSender(inbox, material_source, material_policy)
                if inbox is not None and material_source is not None and material_policy is not None
                else None
            )
            consumer = (
                MaterialConsumer(inbox, material_target)
                if inbox is not None and material_target is not None
                else None
            )
            interactions = (
                ModuleInteractions(interaction_directory)
                if interaction_directory is not None
                else None
            )
            result = object.__new__(cls)
            result._module_id = module_id
            result._storage = storage
            result._models = models
            result._material_sender = sender
            result._material_consumer = consumer
            result._runtime_directory = runtime_directory
            result._interactions = interactions
            result._tasks = tasks
            result._resources = resources.pop_all()
            return result

    @property
    def module_id(self) -> str:
        """The configured module ID; the Storage client verifies it before use."""
        return self._module_id

    @property
    def storage(self) -> RemoteStorageClient:
        """Authenticated reads, batch writes and the existing durable subscription facade."""
        if self._storage is None:
            raise RuntimeError("Storage is not configured for this module context")
        return self._storage

    @property
    def models(self) -> GatewayClient | None:
        """Gateway client if a trusted endpoint was configured; not a readiness probe."""
        return self._models

    @property
    def material_sender(self) -> MaterialSender | None:
        return self._material_sender

    @property
    def material_consumer(self) -> MaterialConsumer | None:
        return self._material_consumer

    @property
    def interactions(self) -> ModuleInteractions | None:
        """Settings and tasks for only the operator-bound directory, if configured."""
        return self._interactions

    @property
    def tasks(self) -> RemoteModuleWorker | None:
        """Task-only HTTP handoff, if configured; does not open an interaction store."""
        return self._tasks

    def report_ready(self) -> None:
        """Atomically publish readiness now; call regularly from a healthy worker loop."""
        if self._runtime_directory is None:
            raise RuntimeError("runtime heartbeat is not configured; pass runtime_directory")
        publish_ready(self._runtime_directory)

    def close(self) -> None:
        """Close HTTP clients without removing any queues, registrations, or readiness marker."""
        self._resources.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()
