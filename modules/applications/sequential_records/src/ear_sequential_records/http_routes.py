"""Timeline API surface provided only when the application package is installed."""

from __future__ import annotations

import re

from ear_sequential_records import source_timeline


def mount_queries(routes):
    http = routes.http

    def source_events(request, query):
        reader, subject, chat, time_projection = query
        values = http.params(
            request,
            {"start", "end", "kind", "collection_channel_id", "source", "limit", "cursor", "view"},
        )
        if not values:
            with reader() as client:
                kinds = source_timeline.readable_types(client, client.registry, chat=chat)
            return http.response({"kinds": kinds})
        kind = values.get("kind", "")
        source = values.get("collection_channel_id")
        view = values.get("view")
        if view not in (None, "records") or (view and "source" in values):
            raise http.error(422, "invalid_input")
        legacy_source = values.get("source")
        if view is None and source is None and legacy_source is None:
            legacy_source = "all"
        if legacy_source is not None and (
            source is not None or not source_timeline.legacy_view.valid_filter(kind, legacy_source)
        ):
            raise http.error(422, "invalid_input")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", kind) or (
            source is not None and not source.strip()
        ):
            raise http.error(422, "invalid_input")
        if kind in source_timeline.CHAT and not chat:
            raise http.error(404, "not_found")
        time = source_timeline.window(values.get("start", ""), values.get("end", ""))
        limit, cursor = http.pagination({"limit": str(source_timeline.MAX_PAGE), **values})
        if limit > source_timeline.MAX_PAGE:
            raise http.error(422, "invalid_input")
        with reader() as client:
            registry = client.registry
            # Storage omits unreadable types from this principal's registry. Never
            # distinguish an undisclosed registration from a nonexistent name.
            if kind not in registry:
                raise http.error(403, "forbidden")
            if not source_timeline.registered(registry, kind):
                raise http.error(404, "not_found")
            if (
                legacy_source is not None
                and kind in source_timeline.CHAT
                and not (registry.is_core(kind) and registry.writer_of(kind) == "adapter")
            ):
                raise http.error(404, "not_found")
            return http.response(
                source_timeline.page(
                    client,
                    kind,
                    time,
                    source,
                    limit,
                    cursor,
                    projection=time_projection,
                    subject=subject,
                    legacy_source=legacy_source,
                )
            )

    routes.get("source-timeline", "query.sequential", source_events, legacy=True)
    routes.get("week-coverage", "query.coverage", lambda req, query: query(req))
