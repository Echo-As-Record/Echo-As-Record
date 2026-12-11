"""Generic query registration, independent grants and prior results without a worker."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from ear_api import builtins
from ear_api.app import create_app
from ear_api.module_manifests import discover_installed_modules
from ear_module_sdk.bindings import Bindings
from fastapi.testclient import TestClient

from .conftest import STORAGE_ADMIN, STORAGE_USER, headers, settings
from .test_account_module_controls import control
from .test_account_module_controls import lane as lane
from .test_multiuser import KEY_A, KEY_B, auth


@pytest.mark.parametrize("granted", [{}, {"query.activity": 2}, {"query.activity": 1}])
def test_unseen_readonly_app_needs_grant_and_compatible_service(gateway, monkeypatch, granted):
    # No producer, extraction adapter, credential claim or LLM is part of this module's catalog.
    _, storage, _ = gateway
    item = discover_installed_modules()["activity_notes"]
    candidate = "unseen_reader"
    item = replace(
        item,
        manifest=item.manifest.model_copy(
            update={
                "metadata": item.manifest.metadata.model_copy(update={"id": candidate}),
                "bindings": Bindings.model_validate(
                    {"version": 1, "requires": [{"name": "query.activity", "version": 1}]}
                ),
            }
        ),
    )

    def register(routes):
        routes.get("recent", "query.activity", lambda request, query: query.list(request))
        routes.get("forbidden", "query.artifact", lambda request, query: query.list(request))

    original = builtins.provider
    monkeypatch.setattr(
        builtins,
        "provider",
        lambda key: SimpleNamespace(mount_queries=register) if key == candidate else original(key),
    )
    # A private mock transport is enough for the ordinary Storage identity and query.
    import httpx
    from ear_api.upstream import Upstream

    cfg = settings("http://query-storage.invalid")
    with TestClient(storage.app) as db:

        def wire(req):
            result = db.request(req.method, req.url.path, headers=req.headers, content=req.content)
            return httpx.Response(result.status_code, content=result.content)

        remote = Upstream(cfg, transport=httpx.MockTransport(wire))
        for external in (False, True):
            app = create_app(
                cfg,
                upstream=remote,
                installed_catalog={candidate: replace(item, external=external)},
                application_query_grants={candidate: granted},
            )
            with TestClient(app) as web:
                path = "/v1/apps/unseen_reader/recent"
                reply = web.get(path, headers=headers())
                if external or granted != {"query.activity": 1}:
                    assert reply.status_code == 404
                else:
                    assert reply.status_code == 200 and reply.json()["items"] == []
                    assert web.get(path).status_code == 401
                assert (
                    web.get("/v1/apps/unseen_reader/forbidden", headers=headers()).status_code
                    == 404
                )
                assert web.get("/v1/timeline", headers=headers()).status_code == 404
                assert web.get("/v1/source-timeline", headers=headers()).status_code == 404
                assert STORAGE_USER not in reply.text and STORAGE_ADMIN not in reply.text


def test_web_projection_scope_is_bound_to_app_and_account(lane):
    web, owner, other, _, _ = lane
    route = "/v1/apps/activity_notes/records/artifact"
    assert control(web, KEY_A, "activity_notes", True).status_code == 200
    assert web.get(route, headers=auth(KEY_A)).status_code == 200
    assert web.get(route, headers=auth(KEY_B)).status_code == 404
    assert not other.requests
    assert (
        web.get("/v1/apps/activity_notes/source-timeline", headers=auth(KEY_A)).status_code == 404
    )
    assert web.get(route + "?account=another", headers=auth(KEY_A)).status_code == 422
    assert web.post(route, headers=auth(KEY_A)).status_code != 200
    assert control(web, KEY_A, "activity_notes", False, 2).status_code == 200
    before = owner.requests.copy()
    assert web.get(route, headers=auth(KEY_A)).status_code == 404
    assert owner.requests == before
    # Shared user-authorized business API remains independent of app enablement.
    assert web.get("/v1/records/artifact", headers=auth(KEY_A)).status_code == 200
