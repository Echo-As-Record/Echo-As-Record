"""Generic query registration, independent grants and prior results without a worker."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from ear_api import application_queries, builtins
from ear_api.app import create_app
from ear_api.module_manifests import discover_installed_modules
from ear_module_sdk.bindings import Bindings
from fastapi import FastAPI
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


@pytest.mark.parametrize("external,grants", [(False, {}), (True, None)])
def test_shared_ui_helpers_require_a_bound_trusted_query_provider(external, grants):
    # Neither a matching name nor an asset snapshot confers a host request helper.
    module = "sequential_records"
    item = discover_installed_modules()[module]
    asset = "sequential-records.js"
    frozen = replace(item, external=external, frozen_assets={asset: b"/* frozen */"})
    app = create_app(
        settings("http://query-storage.invalid"),
        installed_catalog={module: frozen},
        application_query_grants=grants,
    )
    with TestClient(app) as web:
        views = web.get("/v1/web-views").json()["modules"]
        assert all("ui_capabilities" not in row and "query_namespace" not in row for row in views)
        for path in ("/v1/source-timeline", f"/v1/apps/{module}/source-timeline"):
            assert web.get(path, headers=headers()).status_code == 404
        assert web.get(f"/results/module-assets/{module}/{asset}").content == b"/* frozen */"


def test_frozen_view_helpers_are_available_only_to_the_enabled_account(monkeypatch, request):
    module = "sequential_records"
    asset = "sequential-records.js"
    item = discover_installed_modules()[module]
    frozen = replace(item, frozen_assets={asset: b"/* released */"})
    monkeypatch.setattr(
        "ear_api.multiuser.load_managed_catalog", lambda *args, **kwargs: {module: frozen}
    )
    web, *_ = request.getfixturevalue("lane")
    assert control(web, KEY_A, module, True).status_code == 200
    assert web.get(f"/results/module-assets/{module}/{asset}").content == b"/* released */"
    (row,) = web.get("/v1/web-views", headers=auth(KEY_A)).json()["modules"]
    assert row["id"] == module and "transcript.edit" in row["ui_capabilities"]
    assert not web.get("/v1/web-views", headers=auth(KEY_B)).json()["modules"]
    assert control(web, KEY_A, module, False, 2).status_code == 200
    assert not web.get("/v1/web-views", headers=auth(KEY_A)).json()["modules"]


def test_client_support_receipts_keep_grants_and_both_compatibility_paths():
    raw_materials = discover_installed_modules()["raw_materials"]
    assert raw_materials.manifest.metadata.category == "client_support"
    app = FastAPI()
    calls = []

    def authenticated(request):
        calls.append("authenticated")
        return "owner"

    def require_feature(feature):
        calls.append(feature)
        return None

    async def history(before):
        calls.append(before)
        return {"items": [], "next_before": None}

    mounted = application_queries.mount(
        app,
        catalog={"raw_materials": raw_materials},
        grants=application_queries.RELEASE_GRANTS,
        factories={"query.receipts": lambda binding, policy, request: history},
        authenticated=authenticated,
        require_application=require_feature,
    )
    assert mounted == {"raw_materials"}

    @app.middleware("http")
    async def bounded_body(request, call_next):
        request.scope["ear_api.body"] = b""
        return await call_next(request)

    with TestClient(app) as client:
        for path in ("/v1/raw-materials", "/v1/apps/raw_materials/raw-materials"):
            response = client.get(path, params={"before": 3})
            assert response.status_code == 200
            assert response.json() == {"items": [], "next_before": None}
    assert calls == ["authenticated", "raw_materials", 3] * 2


@pytest.mark.parametrize("external", [False, True])
def test_receipt_projection_rejects_impersonation_before_loading_provider(monkeypatch, external):
    item = discover_installed_modules()["raw_materials"]
    # Neither an external copy of the official identity nor another client-support
    # module can acquire the private reader by requesting the same service.
    key = "raw_materials" if external else "other_receipts"
    metadata = item.manifest.metadata.model_copy(update={"id": key})
    candidate = replace(
        item, external=external, manifest=item.manifest.model_copy(update={"metadata": metadata})
    )
    monkeypatch.setattr(builtins, "provider", lambda _: pytest.fail("untrusted provider lookup"))
    assert not application_queries.mount(
        FastAPI(),
        catalog={key: candidate},
        grants={key: {"query.receipts": 1}},
        factories={"query.receipts": lambda *_: pytest.fail("private reader acquired")},
        authenticated=lambda _: None,
        require_application=lambda _: None,
    )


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
