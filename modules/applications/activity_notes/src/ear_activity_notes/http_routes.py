"""Read only committed activities and artifacts, never invoke extraction."""


def mount_queries(routes):
    routes.get("timeline", "query.activity", lambda req, query: query.list(req), legacy=True)
    routes.get("records/artifact", "query.artifact", lambda req, query: query.list(req))
    routes.get(
        "records/activity/{record_id}", "query.activity", lambda req, query: query.detail(req)
    )
    routes.get("week-coverage", "query.coverage", lambda req, query: query(req))
