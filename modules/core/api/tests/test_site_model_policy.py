"""Synthetic managed-only HTTP and cached personal lanes; no provider traffic."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from ear_api.boundary import Boundary
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.site_model_policy import PolicyConflict, SiteModelPolicy
from fastapi.testclient import TestClient

from .test_dynamic_accounts import FRONT_C, C, D
from .test_dynamic_accounts import terminals as terminals
from .test_managed_accounts_http import BASE, MODEL, fail, write_headers
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import ORIGIN, auth

ROUTE = "/v1/settings/model-policy"
OFF = {"approved_base_urls": [], "allow_public_https": False}
CHANGE = {"expected_revision": "a" * 64, "approved_base_urls": [BASE], "allow_public_https": False}
PROFILE = {"base_url": BASE, "model": "fixture", "api_key": "synthetic-key", "expected_revision": 1}


class Store:
    def __init__(self):
        self.policy = SiteModelPolicy("a" * 64, (), False)
        self.broken = False
        self.writes = 0

    def read(self):
        if self.broken:
            raise OSError("/private/synthetic/path")
        return self.policy

    def update(self, expected_revision, approved_base_urls, allow_public_https):
        if self.read().revision != expected_revision:
            raise PolicyConflict("/private/synthetic/path")
        assert isinstance(approved_base_urls, tuple)
        if approved_base_urls == ("https://rejected.invalid",):
            raise ValueError("/private/synthetic/path")
        self.writes += 1
        self.policy = SiteModelPolicy(f"{self.writes:064x}", approved_base_urls, allow_public_https)
        return self.policy


@pytest.fixture
def live(fresh_env):
    store = Store()
    config = MultiuserSettings.model_validate(fresh_env.config)
    with TestClient(create_multiuser_app(config, site_model_policy=store), base_url=ORIGIN) as web:
        yield web, store, write_headers(fresh_env.admin)


def test_not_exposed_without_store(fresh_env):
    with TestClient(fresh_env.app(), base_url=ORIGIN) as web:
        admin = write_headers(fresh_env.admin)
        fail(web.get(ROUTE, headers=admin), 404, "not_found")
        fail(web.put(ROUTE, headers=admin, json=CHANGE), 404, "not_found")


def test_only_managed_admin_same_origin_and_exact_route(live, fresh_env):
    web, store, admin = live
    user = write_headers(fresh_env.enroll(C))
    fail(web.get(ROUTE), 401, "unauthenticated")
    fail(web.get(ROUTE, headers=user), 403, "admin_required")
    fail(web.put(ROUTE, headers=user, json=CHANGE), 403, "admin_required")
    fail(web.put(ROUTE, headers=auth(fresh_env.admin), json=CHANGE), 403, "origin_required")
    for bad in ({"Origin": "https://other.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
        fail(web.put(ROUTE, headers=admin | bad, json=CHANGE), 403, "cross_origin_denied")
    fail(web.get(ROUTE + "?subject=C", headers=admin), 422, "invalid_input")
    fail(web.request("GET", ROUTE, headers=admin, json={}), 422, "invalid_input")
    fail(web.get(ROUTE.replace("policy", "%70olicy"), headers=admin), 404, "not_found")
    fail(web.post(ROUTE, headers=admin, json=CHANGE), 404, "not_found")
    assert store.writes == 0 and not store.policy.enabled
    # No personal lane is required for the bootstrap admin.
    result = web.get(ROUTE, headers=admin)
    assert result.headers["cache-control"] == "no-store"
    assert result.json() == OFF | {"revision": "a" * 64}
    assert web.get("/v1/settings/system/model", headers=admin).json() == {"mode": "account"}


def test_role_rechecked_after_receiving_admin_body(live, fresh_env, monkeypatch):
    web, store, admin = live
    other = fresh_env.directory.create(fresh_env.admin, subject=C, role="admin").credential
    prepare = Boundary._prepare

    async def demote(self, scope, receive):
        result = await prepare(self, scope, receive)
        fresh_env.directory.set_role(other, subject="operator", role="user", expected_revision=1)
        return result

    monkeypatch.setattr(Boundary, "_prepare", demote)
    fail(web.put(ROUTE, headers=admin, json=CHANGE), 403, "admin_required")
    assert store.writes == 0


def test_closed_body_and_route_scoped_size_and_revision_limits(live):
    web, store, admin = live
    for bad in (
        {"expected_revision": 1},
        {"expected_revision": "0" * 63},
        {"expected_revision": "A" * 64},
        {"allow_public_https": 1},
        {"allow_public_https": "true"},
        {"approved_base_urls": BASE},
        {"approved_base_urls": [1]},
        {"approved_base_urls": [BASE] * 2},
        {"approved_base_urls": [f"https://m{i}.invalid" for i in range(33)]},
        {"approved_base_urls": ["https://rejected.invalid"]},
        {"api_key": "synthetic-key"},
        {"approved_base_urls": ["http://insecure.invalid"]},
        {"approved_base_urls": [BASE + "?x"]},
    ):
        fail(web.put(ROUTE, headers=admin, json=CHANGE | bad), 422, "invalid_input")
    for key in CHANGE:
        fail(
            web.put(ROUTE, headers=admin, json={k: v for k, v in CHANGE.items() if k != key}),
            422,
            "invalid_input",
        )
    fail(web.put(ROUTE, headers=admin, content=b"{}"), 415, "json_required")
    headers = admin | {"Content-Type": "application/json"}
    raw = (
        '{"expected_revision":"'
        + "a" * 64
        + '","approved_base_urls":[],"allow_public_https":true,"allow_public_https":false}'
    )
    fail(web.put(ROUTE, headers=headers, content=raw), 422, "invalid_input")
    fail(web.put(ROUTE, headers=headers, content=b" " * 70000), 413, "body_too_large")
    assert store.writes == 0
    bases = [f"https://m{i}.invalid/".ljust(2048, "x") for i in range(32)]
    desired = {"approved_base_urls": bases, "allow_public_https": True}
    assert web.put(ROUTE, headers=admin, json=CHANGE | desired).json() == desired | {
        "revision": store.policy.revision
    }
    assert store.policy.enabled
    fail(
        web.put(
            "/v1/settings/system/module-controls/activity", headers=headers, content=b" " * 65537
        ),
        413,
        "body_too_large",
    )
    fail(
        web.put(
            "/v1/settings/system/module-controls/activity",
            headers=admin,
            json={"expected_revision": "a" * 64, "enabled": True},
        ),
        422,
        "invalid_input",
    )


def test_competing_admin_updates_keep_one_winner(live):
    web, store, admin = live
    start = Barrier(2)

    def put(public):
        start.wait(timeout=5)
        return web.put(ROUTE, headers=admin, json=CHANGE | {"allow_public_https": public})

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(put, (True, False)))
    winner, loser = sorted(replies, key=lambda r: r.status_code)
    assert winner.status_code == 200 and store.writes == 1
    fail(loser, 409, "model_policy_conflict")
    assert web.get(ROUTE, headers=admin).json() == winner.json()


def test_cached_lanes_follow_grants_revocation_and_recovery(live, fresh_env, terminals):
    web, store, admin = live
    user = write_headers(fresh_env.enroll(C, ready=True))
    other = write_headers(fresh_env.enroll(D, ready=True))
    desc = fresh_env.descriptor()
    fresh_env.publish(C, desc)
    fresh_env.publish(D, fresh_env.descriptor(D))
    path = Path(desc["model_profile_file"])
    fail(web.get(ROUTE, headers=auth(FRONT_C)), 401, "unauthenticated")
    # Static startup settings allow BASE, but the injected policy starts disabled.
    for headers in (user, other):
        assert web.get(MODEL, headers=headers).json()["approved_base_urls"] == []
    fail(web.put(MODEL, headers=user, json=PROFILE), 422, "account_model_base_not_approved")
    assert not path.exists()
    assert web.put(ROUTE, headers=admin, json=CHANGE).status_code == 200
    assert web.put(MODEL, headers=user, json=PROFILE).json()["configured"]
    original = path.read_bytes()
    assert web.get(MODEL, headers=other).json()["approved_base_urls"] == [BASE]
    assert not web.get(MODEL, headers=other).json()["has_api_key"]
    public = {"approved_base_urls": [], "allow_public_https": True}
    assert (
        web.put(
            ROUTE, headers=admin, json=public | {"expected_revision": store.policy.revision}
        ).status_code
        == 200
    )
    assert store.policy.enabled and web.get(MODEL, headers=user).json()["allow_public_https"]
    change = {"expected_revision": 2, "model": "fixture", "base_url": "https://test.example.com/v1"}
    fail(web.put(MODEL, headers=user, json=change), 422, "account_model_key_required")
    assert (
        web.put(
            ROUTE, headers=admin, json=OFF | {"expected_revision": store.policy.revision}
        ).status_code
        == 200
    )
    hidden = {
        "revision": 2,
        "base_url": None,
        "model": None,
        "configured": False,
        "has_api_key": True,
        "approved_base_urls": [],
    }
    assert web.get(MODEL, headers=user).json() == hidden
    fail(
        web.put(MODEL, headers=user, json=PROFILE | {"expected_revision": 2}),
        422,
        "account_model_base_not_approved",
    )
    assert path.read_bytes() == original
    store.policy = SiteModelPolicy("b" * 64, (BASE,), False)
    assert web.get(MODEL, headers=user).json()["configured"]
    store.broken = True
    fail(web.get(ROUTE, headers=admin), 503, "model_policy_unavailable")
    fail(web.put(ROUTE, headers=admin, json=CHANGE), 503, "model_policy_unavailable")
    assert web.get(MODEL, headers=user).json() == hidden
    fail(
        web.put(MODEL, headers=user, json=PROFILE | {"expected_revision": 2}),
        503,
        "model_policy_unavailable",
    )
    assert path.read_bytes() == original
    clear = {"expected_revision": 2, "clear": True}
    assert web.put(MODEL, headers=user, json=clear).json() == hidden | {
        "revision": 3,
        "has_api_key": False,
    }
    assert PROFILE["api_key"] not in path.read_text()
    store.broken = False
    assert not web.get(MODEL, headers=user).json()["configured"]
