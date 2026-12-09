"""Account-user transport for small source materials; the inbox, not Web, owns delivery.

Operator-owned bindings are deliberately separate from presentation manifests. Worker
requests enter through a separate identity gate; no public request selects a tenant.
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from dataclasses import asdict
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal, Self

from ear_contracts import SemanticRecord
from ear_contracts.source_material import Material
from ear_materials import (
    Delivery,
    Inbox,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
)
from ear_materials.policy import Route
from ear_module_sdk.module_contract import Application, Collection, MaterialFormat, Preprocessing
from ear_storage_client import Query
from fastapi import FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.account_module_controls import AccountModuleControls, PolicySnapshot
from ear_api.config import Binding
from ear_api.interaction_paths import require_private_settings_root
from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError, Upstream

UPLOAD = "/api/v1/source-materials"
RESULTS = "/v1/module-results"
MAX_PAYLOAD = 64 * 1024  # Also subject to the gateway's ordinary buffered request cap.
_ID = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"
Identifier = Annotated[str, Field(pattern=_ID, max_length=55)]
_HEADERS = {
    "content-type": "media_type",
    "x-ear-material-kind": "kind",
    "x-ear-material-version": "version",
    "x-ear-material-id": "material_id",
    "x-ear-material-captured-at": "captured_at",
    "x-ear-material-ended-at": "ended_at",
    "x-ear-material-capture-id": "capture_id",
}


class ResultView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    producer: Identifier
    type: Annotated[str, Field(pattern=_ID, max_length=64)]


class MaterialBindings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    version: Literal[1]
    routes: list[Route] = Field(max_length=128)
    results: dict[Identifier, ResultView] = Field(max_length=128)

    @model_validator(mode="after")
    def unambiguous(self) -> Self:
        if len({r.kind for r in self.routes}) != len(self.routes) or any(
            not re.fullmatch(_ID, r.source) or r.max_bytes > MAX_PAYLOAD for r in self.routes
        ):
            raise ValueError("small account uploads require one configured collection per kind")
        if any(not v.type.startswith(v.producer + "_") for v in self.results.values()):
            raise ValueError("result type outside producer namespace")
        return self


def _reader_token(root: Path, subject: str, module: str) -> str:
    # Operator-provisioned, per-account reader. No user-controlled path or credentials.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", subject):
        raise GatewayError(503, "result_reader_unavailable")
    file = PrivateSettingsFile(
        root / subject / "result-readers.json",
        16384,
        "result_reader_unavailable",
        trusted_parents=True,
    )
    with file.locked(write=False) as fd:
        raw = file.read(fd)
    try:
        conf = load_json_object(raw or b"", max_bytes=16384, authority=False)
        readers = conf["readers"]
        if (
            set(conf) != {"version", "readers"}
            or type(conf["version"]) is not int
            or conf["version"] != 1
            or not isinstance(readers, dict)
            or len(readers) > 128
        ):
            raise ValueError
        if any(
            not re.fullmatch(_ID, k)
            or not isinstance(v, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", v)
            for k, v in readers.items()
        ) or len(set(readers.values())) != len(readers):
            raise ValueError
        return readers[module]
    except (KeyError, ValueError, TypeError):
        raise GatewayError(503, "result_reader_unavailable") from None


def _bindings(root: Path) -> MaterialBindings:
    file = PrivateSettingsFile(
        root / "bindings.json", 65536, "module_bindings_unavailable", trusted_parents=True
    )
    with file.locked(write=False) as fd:
        raw = file.read(fd)
    if raw is None:
        raise GatewayError(503, "module_bindings_unavailable")
    try:
        data = load_json_object(raw, authority=False)
        if type(data.get("version")) is not int:
            raise ValueError
        return MaterialBindings.model_validate(data)
    except ValueError:
        raise GatewayError(503, "module_bindings_unavailable") from None


def _account_inbox_path(root: Path, subject: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", subject):
        raise GatewayError(503, "module_binding_unavailable")
    try:
        # API-owned/disjoint: workers do not mount these directories. Never create a
        # missing account lane or infer an account from request data.
        for directory in (root, root / subject, root / subject / "inbox"):
            require_private_settings_root(directory)
        return root / subject / "inbox"
    except (ValueError, OSError, RuntimeError):
        raise GatewayError(503, "module_binding_unavailable") from None


def initialize_inbox(root: Path, subject: str) -> None:
    """Offline deployment action only; never called by the public application."""
    Inbox.initialize_bound(_account_inbox_path(root, subject), subject)


def _inbox(root: Path, subject: str) -> Inbox:
    try:
        return Inbox.open_bound(_account_inbox_path(root, subject), subject)
    except (ValueError, OSError, MaterialUnavailable):
        raise GatewayError(503, "module_binding_unavailable") from None


def _metadata(request: Request) -> Material:
    values = {}
    if request.query_params or any(
        k.startswith("x-ear-material-") and k not in _HEADERS for k in request.headers
    ):
        raise GatewayError(422, "invalid_material_metadata")
    for name, field in _HEADERS.items():
        header = request.headers.getlist(name)
        if not header and field in {"ended_at", "capture_id"}:
            continue
        if len(header) != 1 or not re.fullmatch(r"[!-~]{1,256}", header[0]) or "," in header[0]:
            raise GatewayError(422, "invalid_material_metadata")
        values[field] = header[0]
    if not re.fullmatch(r"[1-9][0-9]{0,9}", values["version"]):
        raise GatewayError(422, "invalid_material_metadata")
    return Material.model_validate({**values, "version": int(values["version"])})


def task_operation(
    root: Path,
    subject: str,
    module_id: str,
    action: str,
    body: dict,
    *,
    contract: Preprocessing | None = None,
) -> tuple[int, dict]:
    """Only the two admitted queue operations use the legacy delivery adapter."""
    if action == "claim":
        return worker_operation(root, subject, module_id, action, body, contract=contract)
    if action == "complete":
        return worker_operation(root, subject, module_id, action, body)
    raise GatewayError(404, "not_found")


def worker_operation(
    root: Path,
    subject: str,
    module_id: str,
    action: str,
    body: dict,
    *,
    contract: Preprocessing | None = None,
) -> tuple[int, dict]:
    """Trusted caller already checked exact worker capability and current effective admission."""
    inbox = _inbox(root, subject)
    try:
        if action == "claim" and set(body) == {"operation", "expires"}:
            # The caller verified the scheduler signature for this worker; consume
            # that exact one-use operation in the same store as the claim.
            def admissible(delivery: Delivery) -> None:
                material = delivery.material
                if (
                    contract is not None
                    and MaterialFormat(kind=material.kind, version=material.version)
                    not in contract.accepts_materials
                ):
                    raise GatewayError(409, "module_material_contract_mismatch")

            job = inbox.claim_remote(
                module_id,
                max_bytes=MAX_PAYLOAD,
                operation=body["operation"],
                expires=body["expires"],
                check_delivery=admissible,
            )
            if job is None:
                return 200, {"job": None}
            delivery, payload, token = job
            return 200, {
                "job": {
                    "id": delivery.id,
                    "claim_token": token,
                    "source": delivery.source,
                    "material": delivery.material.model_dump(mode="json"),
                    "payload_base64": base64.b64encode(payload).decode("ascii"),
                }
            }
        if (
            action == "complete"
            and set(body) == {"id", "claim_token"}
            and all(isinstance(v, str) for v in body.values())
        ):
            inbox.complete_remote(module_id, body["id"], body["claim_token"])
            return 200, {"state": "dispatched"}
        return 422, {"code": "invalid_input"}
    except MaterialRejected:
        return 404, {"code": "claim_not_found"}
    except MaterialUnavailable:
        return 503, {"code": "module_delivery_unavailable"}


def register_managed_materials(
    app: FastAPI,
    *,
    root: Path,
    subject: str,
    controls: AccountModuleControls,
    catalog: InstalledCatalog,
    authenticated: Callable[[Request], Binding],
    remote: Upstream,
) -> None:
    def user(request: Request) -> Binding:
        binding = authenticated(request)
        if binding.subject != subject or binding.role != "user":
            raise GatewayError(403, "user_required")
        return binding

    def allowed(module: str, category: str, snapshot: PolicySnapshot) -> None:
        item = catalog.get(module)
        if not item or not item.external or item.manifest.metadata.category != category:
            raise GatewayError(409, "module_dependency_unavailable")
        if snapshot.conflicted(module):
            raise GatewayError(409, "module_configuration_conflict")
        if not snapshot.own_enabled(module):
            raise GatewayError(403, "module_not_enabled")
        if snapshot.blockers(module):
            raise GatewayError(409, "module_dependency_unavailable")

    @app.post(UPLOAD)
    def accept(request: Request):
        user(request)
        material = _metadata(request)
        configured = _bindings(root)
        route = next(
            (
                r
                for r in configured.routes
                if r.kind == material.kind and material.version in r.versions
            ),
            None,
        )
        if route is None:
            raise GatewayError(403, "material_route_unavailable")
        payload = request.scope["ear_api.body"]
        if not payload or len(payload) > route.max_bytes:
            raise GatewayError(413 if payload else 422, "invalid_material_size")
        try:
            # Revalidate the original external identity after buffering, in the
            # same lock order as worker admission (lifecycle, then policy).
            with request.scope["ear_api.managed_admission"](), controls.admission() as policy:
                allowed(route.source, "collection", policy)
                allowed(route.target, "preprocessing", policy)
                # Declarations narrow operator-approved routes; never build a route from them.
                source = catalog[route.source].manifest.contract
                target = catalog[route.target].manifest.contract
                fmt = MaterialFormat(kind=material.kind, version=material.version)
                if (isinstance(source, Collection) and fmt not in source.produces_materials) or (
                    isinstance(target, Preprocessing) and fmt not in target.accepts_materials
                ):
                    raise GatewayError(409, "module_material_contract_mismatch")
                receipt = _inbox(root, subject).accept(
                    route.source, material, BytesIO(payload), Policy([route])
                )
        except MaterialConflict:
            raise GatewayError(409, "material_conflict") from None
        except MaterialRejected:
            raise GatewayError(403, "material_rejected") from None
        except MaterialUnavailable:
            raise GatewayError(503, "material_intake_unavailable") from None
        return asdict(receipt)

    @app.get(RESULTS + "/{module_id}")
    def results(request: Request, module_id: str):
        binding = user(request)
        cursors = request.query_params.getlist("cursor")
        if (
            set(request.query_params) - {"cursor"}
            or len(cursors) > 1
            or any(not 1 <= len(c) <= 512 for c in cursors)
        ):
            raise GatewayError(422, "invalid_input")
        view = _bindings(root).results.get(module_id)
        if view is None:
            raise GatewayError(404, "not_found")
        snapshot = controls.snapshot()
        allowed(module_id, "application", snapshot)
        allowed(view.producer, "preprocessing", snapshot)
        if view.producer not in catalog[module_id].manifest.requires:
            raise GatewayError(409, "module_dependency_unavailable")
        producer = catalog[view.producer].manifest.contract
        consumer = catalog[module_id].manifest.contract
        if (isinstance(producer, Preprocessing) and not producer.publishes(view.type)) or (
            isinstance(consumer, Application) and view.type not in consumer.reads_records
        ):
            raise GatewayError(409, "module_result_contract_mismatch")
        reader = _reader_token(root, subject, module_id)
        with remote.module_reader(binding, module=module_id, token=reader) as client:
            page = client.query(Query(view.type, limit=25, cursor=cursors[0] if cursors else None))
        items = []
        for record in page.items:
            if (
                not isinstance(record, SemanticRecord)
                or record.data_type != view.type
                or record.writer != view.producer
            ):
                raise GatewayError(503, "invalid_module_result")
            items.append({"id": record.id, "payload": record.payload})
        return {"items": items, **({"next_cursor": page.next_cursor} if page.next_cursor else {})}


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Initialize a new, owner-private account material inbox offline."
    )
    parser.add_argument("action", choices=["init-inbox"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--subject", required=True)
    args = parser.parse_args()
    initialize_inbox(args.root, args.subject)
