"""Trusted release GET adapters; a declaration is neither a grant nor a reader.

The only ambient identity is the current API request's server-selected account.
Adapters receive one bound projection, not a general Upstream, settings or token.
In-process adapters are reviewed release code, not a sandbox for external packages.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from inspect import iscoroutinefunction
from types import MappingProxyType

from ear_contracts.optional_sources import CHAT_TYPES
from ear_contracts.sequential import SequentialRecord
from ear_module_sdk.bindings import MissingCapability, resolve_bindings
from ear_storage_client import PermissionDenied, Query
from fastapi import Request

from ear_api import builtins
from ear_api.query_paths import NAMESPACE

# Reviewed release policy (independent of each package). Removing a grant may
# disable that app's projection but never a shared, independently authorized API.
RELEASE_GRANTS: Mapping[str, Mapping[str, int]] = MappingProxyType(
    {
        "activity_notes": MappingProxyType(
            {"query.activity": 1, "query.artifact": 1, "query.coverage": 1}
        ),
        "sequential_records": MappingProxyType({"query.sequential": 1, "query.coverage": 1}),
        "raw_materials": MappingProxyType({"query.receipts": 1}),
    }
)
# Only compatibility URLs need permanent prior host review; new routes never
# escape their module's namespace. Producers and workers are not on this list.
_LEGACY = {
    ("activity_notes", "timeline"),
    ("sequential_records", "source-timeline"),
    ("raw_materials", "raw-materials"),
}
_TAIL = r"[a-z][a-z0-9-]*(?:/(?:[a-z][a-z0-9-]*|\{record_id\}))*"


@dataclass(frozen=True, slots=True)
class Records:
    list: Callable
    detail: Callable


class SequentialReader:
    """Read-only facade for registered sequential types. Storage rechecks live ACLs."""

    def __init__(self, reader, chat):
        self._reader = reader
        self.registry = reader.registry
        self._chat = chat

    def _check(self, kind):
        spec = self.registry.data_types.get(kind)
        if not (spec and spec.kind == "raw_record" and spec.is_sequential_record) or (
            kind in CHAT_TYPES and not self._chat
        ):
            raise PermissionDenied("forbidden")

    def query(self, query: Query):
        self._check(query.data_type)
        # No cross-type predicates or inferred metadata from other records.
        if query.unreferenced_by is not None:
            raise PermissionDenied("forbidden")
        return self._reader.query(query)

    def get(self, record_id):
        # Only linked audio origins are used for the historical compatibility view.
        row = self._reader.get(record_id)
        if row is not None and (
            not isinstance(row, SequentialRecord) or row.data_type != "audio_ref"
        ):
            return None
        return row

    def type_revision(self, kind):
        self._check(kind)
        return self._reader.type_revision(kind)


@contextmanager
def sequential_reader(remote, binding, chat):
    with remote.client(binding) as client:
        yield SequentialReader(client, chat)


class QueryRoutes:
    def __init__(self, app, module, access):
        self._app, self._module, self._access = app, module, access
        self._paths = set()
        self.active = False

    def get(self, tail, capability, handle, *, legacy=False):
        if not re.fullmatch(_TAIL, tail) or tail in self._paths:
            raise ValueError("invalid or duplicate application GET route")
        if legacy and (self._module, tail) not in _LEGACY:
            raise ValueError("unapproved application compatibility route")
        self._paths.add(tail)
        access = self._access.get(capability)
        if access is None:
            return
        self.active = True

        def invoke(request: Request):
            return handle(request, access(request))

        async def invoke_async(request: Request):
            return await handle(request, access(request))

        endpoint = invoke_async if iscoroutinefunction(handle) else invoke
        self._app.add_api_route(f"{NAMESPACE}{self._module}/{tail}", endpoint, methods=["GET"])
        if legacy:
            self._app.add_api_route("/v1/" + tail, endpoint, methods=["GET"])


def mount(app, *, catalog, grants, factories, authenticated, require_application):
    """Return application IDs with active query mounts. No runtime/worker probes."""
    available = dict.fromkeys(factories, 1)
    mounted = set()

    def bind(module, factory, request):
        binding = authenticated(request)
        policy = require_application(module)
        return factory(binding, policy, request)

    for name, item in catalog.items():
        category = item.manifest.metadata.category
        receipts = name == "raw_materials" and category == "client_support"
        if item.external or name not in grants or (category != "application" and not receipts):
            continue
        provider = builtins.provider(name)
        register = getattr(provider, "mount_queries", None)
        if register is None:
            continue
        contract = item.manifest.contract
        if contract is None and not receipts:
            continue
        # Requiring a service does not silently widen the application's declared
        # record scope. Coverage and receipt metadata are projections, not raw rows.
        records = set(getattr(contract, "reads_records", ()))
        classes = set(getattr(contract, "reads_record_classes", ()))
        visible = {
            name: version
            for name, version in available.items()
            if (name not in {"query.activity", "query.artifact"} or name.split(".")[1] in records)
            and (name != "query.sequential" or "sequential_record" in classes)
        }
        try:
            resolved = resolve_bindings(
                item.manifest.bindings, granted=grants[name], available=visible
            )
        except MissingCapability:
            continue
        if not resolved:
            continue
        # No caller-supplied module selector and no accessor for unapproved methods.
        access = MappingProxyType({cap: partial(bind, name, factories[cap]) for cap in resolved})
        routes = QueryRoutes(app, name, access)
        register(routes)
        if routes.active:
            mounted.add(name)
    return frozenset(mounted)
