"""Timeline API surface provided only when the application package is installed."""

from __future__ import annotations

import re

from ear_api.boundary import response
from ear_api.upstream import GatewayError, Upstream
from fastapi import FastAPI, Request

from ear_sequential_records import source_timeline


def mount_http(
    app: FastAPI,
    *,
    authenticated,
    require_application,
    chat_enabled,
    remote: Upstream,
    time_projection,
    **_bindings,
) -> None:
    from ear_api.app import pagination, params

    @app.get("/v1/source-timeline")
    def source_events(request: Request):
        binding = authenticated(request)
        policy = require_application("sequential_records")
        values = params(
            request,
            {"start", "end", "kind", "collection_channel_id", "source", "limit", "cursor", "view"},
        )
        if not values:
            with remote.client(binding) as client:
                kinds = source_timeline.readable_types(
                    client, client.registry, chat=chat_enabled(policy)
                )
            return response({"kinds": kinds})
        kind = values.get("kind", "")
        source = values.get("collection_channel_id")
        view = values.get("view")
        if view not in (None, "records") or (view and "source" in values):
            raise GatewayError(422, "invalid_input")
        legacy_source = values.get("source")
        if view is None and source is None and legacy_source is None:
            legacy_source = "all"
        if legacy_source is not None and (
            source is not None or not source_timeline.legacy_view.valid_filter(kind, legacy_source)
        ):
            raise GatewayError(422, "invalid_input")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", kind) or (
            source is not None and not source.strip()
        ):
            raise GatewayError(422, "invalid_input")
        if kind in source_timeline.CHAT and not chat_enabled(policy):
            raise GatewayError(404, "not_found")
        time = source_timeline.window(values.get("start", ""), values.get("end", ""))
        limit, cursor = pagination({"limit": str(source_timeline.MAX_PAGE), **values})
        if limit > source_timeline.MAX_PAGE:
            raise GatewayError(422, "invalid_input")
        with remote.client(binding) as client:
            registry = client.registry
            # Storage omits unreadable types from this principal's registry. Never
            # distinguish an undisclosed registration from a nonexistent name.
            if kind not in registry:
                raise GatewayError(403, "forbidden")
            if not source_timeline.registered(registry, kind):
                raise GatewayError(404, "not_found")
            if (
                legacy_source is not None
                and kind in source_timeline.CHAT
                and not (registry.is_core(kind) and registry.writer_of(kind) == "adapter")
            ):
                raise GatewayError(404, "not_found")
            return response(
                source_timeline.page(
                    client,
                    kind,
                    time,
                    source,
                    limit,
                    cursor,
                    projection=time_projection,
                    subject=binding.subject,
                    legacy_source=legacy_source,
                )
            )
