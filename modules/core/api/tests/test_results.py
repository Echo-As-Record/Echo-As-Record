"""Web shell routing uses the existing ASGI boundary and reads no records."""

import pytest
from ear_api.app import create_app
from ear_api.boundary import HEADERS
from ear_storage_client.queries import Page
from fastapi.testclient import TestClient

from .conftest import headers, settings
from .test_evidence import evidence_http as evidence_http
from .test_location_upload import CONFIG as LOCATION_CONFIG
from .test_workspace import Assets


def test_results_home_and_same_origin_assets(evidence_http):
    client, wire, config = evidence_http
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 307
    assert root.headers["location"] == "/results/"
    assert root.headers["cache-control"] == "no-store"
    page = client.get("/results/?date=2026-10-12")
    assert page.status_code == 200
    assert config.static_dir is not None
    assert page.content == (config.static_dir / "results.html").read_bytes()
    assets = Assets()
    assets.feed(page.text)
    assert assets.inline_handlers == []
    assert {"/results/results.css", "/results/results.js", "/results/results-modules.js"} <= set(
        assets.urls
    )
    for url in assets.urls:
        r = client.get(url)
        assert r.status_code == 200
        name = url.rsplit("/", 1)[-1]
        assert r.content == (config.static_dir / name).read_bytes()
        for key, value in HEADERS.items():
            assert r.headers[key] == value
    assert client.get("/results/recording-upload.html").status_code == 404
    assert client.get("/results/location_upload.py").status_code == 404
    assert client.get("/workspace/location-view.js").status_code == 404
    assert not wire.requests


@pytest.mark.parametrize(
    "suffix",
    [
        "/",
        "/results.html",
        "/results.js",
        "/results.css",
        "/katex.min.js",
        "/KaTeX-LICENSE.txt",
        "/module-ui.js",
        "/web-reader.js",
        "/results-user-modules.js",
    ],
)
def test_results_only_static_reads(evidence_http, suffix):
    client, wire, _ = evidence_http
    path = "/results" + suffix
    head = client.head(path)
    assert head.status_code == 200 and not head.content
    assert client.post(path).status_code == 405
    assert client.put(path).status_code == 405
    assert client.get(path, headers={"Origin": "https://untrusted.invalid"}).status_code == 403
    assert not wire.requests


@pytest.mark.parametrize(
    "path",
    [
        "/results",
        "/results/index.html",
        "/results/app.js",
        "/results/.env",
        "/results/results-disabled.html",
        "/plugins/results-disabled.html",
        "/plugins/module-center.html",
        "/results/location-view.js",
        "/results/recording-view.js",
        "/results/recording.js",
        "/workspace/katex.min.js",
    ],
)
def test_results_does_not_serve_other_files(evidence_http, path):
    client, wire, _ = evidence_http
    assert client.get(path, follow_redirects=False).status_code == 404
    assert not wire.requests


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_only_old_results_timeline_document_is_gone(evidence_http, method):
    client, wire, _ = evidence_http
    for path in (
        "/results/?view=timeline",
        "/results/results.html?view=timeline",
        "/results/?view=module&view=timel%69ne&item=sequential-records",
    ):
        reply = client.request(method, path)
        assert reply.status_code == 404
        if method == "HEAD":
            assert not reply.content
    for path in (
        "/results/?view=module&item=sequential-records",
        "/results/?view=module&item=timeline",
        "/results/?view=settings",
        "/results/results.js?view=timeline",
    ):
        assert client.request(method, path).status_code == 200
    assert not wire.requests


def test_web_shell_absent_when_static_directory_unconfigured():
    config = settings("http://storage.invalid", static_dir=None)
    with TestClient(create_app(config)) as client:
        assert client.get("/", follow_redirects=False).status_code == 404
        assert client.get("/results/", follow_redirects=False).status_code == 404
        assert client.get("/v1/web-views").status_code == 404


def test_web_views_are_public_presentation_only_without_module_center(evidence_http):
    client, wire, _ = evidence_http
    endpoint = "/v1/web-views"
    result = client.get(endpoint)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json() == {
        "modules": [
            {
                "id": "activity_notes",
                "query_namespace": True,
                "category": "application",
                "frontend": {
                    "label": "活动与笔记",
                    "view_id": "activity-notes",
                    "assets": ["activity-notes.js"],
                    "home": True,
                    "rail_icon": "calendar",
                },
            },
            {
                "id": "sequential_records",
                "query_namespace": True,
                "ui_capabilities": [
                    "transcript.read",
                    "transcript.edit",
                    "material.read",
                    "material.delete",
                ],
                "category": "application",
                "frontend": {
                    "label": "时序记录",
                    "view_id": "sequential-records",
                    "assets": ["sequential-records.js"],
                    "rail_icon": "sequence",
                },
            },
        ]
    }
    for row in result.json()["modules"]:
        (filename,) = row["frontend"]["assets"]
        assert client.get(f"/results/module-assets/{row['id']}/{filename}").status_code == 200
    assert client.get(endpoint, headers=headers()).json() == result.json()
    assert client.get(endpoint + "?extra=1").status_code == 422
    assert client.request("GET", endpoint, content=b"{}").status_code == 422
    assert client.post(endpoint).status_code == 405
    assert client.get(endpoint, headers={"Origin": "https://untrusted.invalid"}).status_code == 403
    assert client.get("/v1/module-center").status_code == 404
    assert client.get("/v1/records/activity").status_code == 401
    assert client.get("/v1/plugins").status_code == 401
    assert not wire.requests


def test_web_views_for_configured_uploads_keep_existing_owner_auth(tmp_path):
    cfg = settings(
        "http://storage.invalid",
        recording_intake_root=tmp_path / "spool",
        recording_intake_owner="owner",
        **LOCATION_CONFIG,
    )
    with TestClient(create_app(cfg)) as client:
        views = client.get("/v1/web-views").json()["modules"]
        assert {m["id"]: m["frontend"]["rail_icon"] for m in views} == {
            "activity_notes": "calendar",
            "sequential_records": "sequence",
            "location_upload": "pin",
            "recording_upload": "microphone",
        }
        for row in views:
            if row["id"] == "recording_upload":
                assert set(row) == {"id", "category", "frontend", "system_settings"}
                assert row["system_settings"] is True  # existence, never values or settings access
            elif row["category"] == "application":
                # Presentation helpers only, not account ACLs, credentials or endpoints.
                keys = {"id", "category", "frontend", "query_namespace"}
                if row["id"] == "sequential_records":
                    keys.add("ui_capabilities")
                assert set(row) == keys
                assert row["query_namespace"] is True
            else:
                assert set(row) == {"id", "category", "frontend"}
        for path in ("/v1/recording-uploads", "/v1/location-uploads"):
            assert client.get(path).status_code == 401
            assert client.get(path, headers=headers(admin=True)).status_code == 403


RECORDING_QUERY = "/v1/recording-intervals?start=2026-10-29T00:00:00Z&end=2026-10-30T00:00:00Z"


def test_recording_intervals_use_existing_grant_and_project_only_times(evidence_http):
    client, wire, _ = evidence_http
    audio = next(r for r in wire.reader.records.values() if r and r.data_type == "audio_ref")
    assert "file_ref" in audio.payload

    def query_only_audio(query):
        assert query.data_type == "audio_ref" and query.time is not None
        assert query.time.start.isoformat() == "2026-10-29T00:00:00+00:00"
        assert query.time.end.isoformat() == "2026-10-30T00:00:00+00:00"
        assert query.limit == 10 and query.cursor == "cursor-a"
        return Page((audio,), "cursor-b")

    wire.reader.query_fn = query_only_audio
    path = RECORDING_QUERY + "&limit=10&cursor=cursor-a"
    assert client.get(path).status_code == 401
    response = client.get(path, headers=headers())
    assert response.status_code == 200
    assert response.json() == {
        "items": [
            {
                "start": audio.event_start.isoformat().replace("+00:00", "Z"),
                "end": audio.event_end.isoformat().replace("+00:00", "Z"),
            }
        ],
        "next_cursor": "cursor-b",
    }
    assert response.headers["cache-control"] == "no-store"
    wire.revoked.add(wire.requests[-1][1])
    assert client.get(path, headers=headers()).status_code == 401


@pytest.mark.parametrize("end", ["", "2026-10-29T00:00:00Z", "2026-11-01T00:00:00Z"])
def test_recording_intervals_require_bounded_nonempty_window(evidence_http, end):
    client, wire, _ = evidence_http
    path = "/v1/recording-intervals?start=2026-10-29T00:00:00Z&end=" + end
    assert client.get(path, headers=headers()).status_code == 422
    assert not wire.requests
