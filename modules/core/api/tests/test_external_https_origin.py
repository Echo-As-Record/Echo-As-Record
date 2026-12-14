"""The managed Ear browser listener admits only explicitly paired origins."""

import pytest
from ear_api import multiuser
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME
from ear_contracts import new_id
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .test_dynamic_accounts import C, D
from .test_dynamic_accounts import terminals as terminals
from .test_managed_accounts_http import fail
from .test_managed_extensions import PERMIT, setup
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import ORIGIN, auth

PUBLIC = "https://ear.example.test"
PUBLIC_HOST = "ear.example.test"
LOOPBACK_HOST = ORIGIN.removeprefix("http://")
ADMIN = "/v1/settings/accounts"


def enable_external(fresh_env):
    fresh_env.config["server"]["external_https_origin"] = PUBLIC


def test_deployment_environment_preserves_shared_config(fresh_env, monkeypatch):
    config = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    assert config.server is not None and config.server.external_https_origin is None
    monkeypatch.setenv("EAR_API_EXTERNAL_HTTPS_ORIGIN", PUBLIC)
    with TestClient(multiuser.create_multiuser_app(config), base_url=ORIGIN) as web:
        assert web.get(PUBLIC + "/results/").status_code == 200
        assert web.get("/results/").status_code == 200
        fail(web.get(PUBLIC + ADMIN), 401, "unauthenticated")
    assert config.server.external_https_origin is None
    assert "external_https_origin" not in fresh_env.config["server"]
    enable_external(fresh_env)
    with pytest.raises(ValueError, match="one managed server configuration source"):
        fresh_env.app()


def test_deployment_environment_is_validated(fresh_env, monkeypatch):
    monkeypatch.setenv("EAR_API_EXTERNAL_HTTPS_ORIGIN", "http://ear.example.test")
    with pytest.raises(ValidationError):
        fresh_env.app()


def test_external_host_remains_opt_in(fresh_env):
    with TestClient(fresh_env.app(), base_url=ORIGIN) as web:
        assert web.get("/health/live").status_code == 200
        assert web.get("/results/").status_code == 200
        fail(web.get(ADMIN), 401, "unauthenticated")
        fail(web.get(PUBLIC + "/results/"), 403, "host_denied")


@pytest.mark.parametrize(
    "invalid",
    [
        "http://ear.example.test",
        PUBLIC + ":443",
        PUBLIC + ":",
        PUBLIC + ":0",
        PUBLIC + ":00080",
        PUBLIC + ":65536",
        PUBLIC + ":８４４３",
        PUBLIC + ":8443:22",
        PUBLIC + ":8443/",
        PUBLIC + ":8443@other.test",
        "https://" + ("a" * 63 + ".") * 3 + "a" * 62 + ":1",
        PUBLIC + "/",
        PUBLIC + "/results/",
        PUBLIC + "?x=1",
        PUBLIC + "#x",
        PUBLIC + ".",
        "https://EAR.example.test",
        "https://*.example.test",
        "https://u@ear.example.test",
        "https://192.0.2.1",
        "https://[2001:db8::1]",
    ],
)
def test_config_rejects_noncanonical_external_https_origin(fresh_env, invalid):
    fresh_env.config["server"]["external_https_origin"] = invalid
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(fresh_env.config)


def test_each_origin_retains_its_own_host_and_csrf_checks(fresh_env):
    enable_external(fresh_env)
    with TestClient(fresh_env.app(), base_url=ORIGIN) as web:
        for base, other in ((ORIGIN, PUBLIC), (PUBLIC, ORIGIN)):
            assert web.get(base + "/health/live").status_code == 200
            entry = web.get(base + "/", follow_redirects=False)
            assert entry.status_code == 307 and entry.headers["Location"] == "/results/"
            assert web.get(base + "/results/").status_code == 200
            asset = web.get(base + "/results/results.js", headers={"Origin": base})
            assert asset.status_code == 200
            fail(web.get(base + ADMIN), 401, "unauthenticated")
            fail(
                web.get(base + "/results/", headers={"Origin": other}),
                403,
                "cross_origin_denied",
            )
            fail(
                web.get(
                    base + "/results/",
                    headers={"Origin": base, "Sec-Fetch-Site": "cross-site"},
                ),
                403,
                "cross_origin_denied",
            )
        fail(
            web.get(
                PUBLIC + "/results/",
                headers=[("Origin", PUBLIC), ("Origin", PUBLIC)],
            ),
            403,
            "cross_origin_denied",
        )
        injected = {
            "X-Forwarded-Host": PUBLIC_HOST,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "127.0.0.1",
            "Forwarded": f"for=127.0.0.1;proto=https;host={PUBLIC_HOST}",
        }
        fail(web.get("https://untrusted.invalid/results/", headers=injected), 403, "host_denied")
        fail(
            web.get(ORIGIN + "/results/", headers=injected | {"Origin": PUBLIC}),
            403,
            "cross_origin_denied",
        )
        fail(
            web.post(PUBLIC + ADMIN, json={"subject": C}, headers=auth(fresh_env.admin)),
            403,
            "origin_required",
        )
        fail(
            web.post(
                PUBLIC + ADMIN,
                json={"subject": C},
                headers=auth(fresh_env.admin) | {"Origin": ORIGIN},
            ),
            403,
            "cross_origin_denied",
        )
        for base, subject in ((PUBLIC, C), (ORIGIN, D)):
            created = web.post(
                base + ADMIN,
                json={"subject": subject},
                headers=auth(fresh_env.admin) | {"Origin": base, "Sec-Fetch-Site": "same-origin"},
            )
            assert created.status_code == 201
            token = created.json()["credential"]
            assert web.get(base + "/v1/me", headers=auth(token)).json()["subject"] == subject
            fail(web.get(base + ADMIN, headers=auth(token)), 403, "admin_required")
            assert (
                web.post(
                    base + ACCOUNT_RUNTIME, json={}, headers=auth(token) | {"Origin": base}
                ).status_code
                == 202
            )


def test_external_host_cannot_reach_configured_internal_callers(fresh_env, terminals, tmp_path):
    enable_external(fresh_env)
    setup(fresh_env, tmp_path)
    fresh_env.enroll(C, ready=True)
    fresh_env.publish(C, fresh_env.descriptor(C))
    caller = auth("Q" * 43)
    with TestClient(fresh_env.app(), base_url=ORIGIN) as web:
        # Ditto when genuinely configured, not merely absent from the environment.
        assert web.get(ORIGIN + PERMIT, headers=caller).status_code == 200
        fail(web.get(PUBLIC + PERMIT, headers=caller), 404, "not_found")
        fail(web.get(PUBLIC + "/v1/module-tasks/settings", headers=caller), 404, "not_found")
        claim = "/v1/module-tasks/claim"
        fail(
            web.post(PUBLIC + claim, headers=caller | {"Origin": PUBLIC}, json={}),
            404,
            "not_found",
        )
        fail(web.post(PUBLIC + claim, headers=caller, json={}), 403, "origin_required")


def test_dynamic_lane_remains_isolated_through_either_origin(fresh_env, terminals):
    enable_external(fresh_env)
    record = new_id()
    terminals[2].seed([record], "synthetic-owner-only")
    path = f"/v1/records/activity/{record}"
    owner, peer = (fresh_env.enroll(subject, ready=True) for subject in (C, D))
    for subject in (C, D):
        # The published lane descriptor still has the original loopback origin.
        dto = fresh_env.descriptor(subject)
        assert dto["account"]["public_origin"] == ORIGIN
        fresh_env.publish(subject, dto)
    with TestClient(fresh_env.app(), base_url=ORIGIN) as web:
        for base in (PUBLIC, ORIGIN):
            node_owner = auth(owner) | {"Origin": base}
            node_peer = auth(peer) | {"Origin": base}
            assert web.get(base + path, headers=node_owner).status_code == 200
            fail(web.get(base + path, headers=node_peer), 404, "not_found")
            fail(web.get(base + path, headers={"Origin": base}), 401, "unauthenticated")
            # This read exercises the nested per-lane Boundary's explicit Host check.
            assert web.get(base + "/v1/recording-uploads", headers=node_owner).status_code == 200
        fail(
            web.get(
                PUBLIC + "/v1/recording-uploads",
                headers=auth(owner) | {"Origin": ORIGIN, "Host": PUBLIC_HOST},
            ),
            403,
            "cross_origin_denied",
        )
        fail(
            web.get(
                ORIGIN + "/v1/recording-uploads",
                headers=auth(owner) | {"Origin": PUBLIC, "Host": LOOPBACK_HOST},
            ),
            403,
            "cross_origin_denied",
        )


@pytest.mark.parametrize("port", [1, 80, 20001, 65535])
def test_direct_tls_never_selects_internal_host(fresh_env, port):
    site = f"{PUBLIC}:{port}"
    fresh_env.config["server"]["external_https_origin"] = site
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    app = multiuser.create_multiuser_app(settings, listener_origin=site)
    with TestClient(app, base_url=site) as web:
        assert web.get("/results/").status_code == 200
        fail(web.get(ADMIN), 401, "unauthenticated")
        for wrong in (ORIGIN, PUBLIC, PUBLIC + ":8443", site.replace("https:", "http:")):
            fail(web.get(wrong + "/results/"), 403, "host_denied")
        fail(web.get("/results/", headers={"Origin": PUBLIC}), 403, "cross_origin_denied")
        fail(web.post(ADMIN, headers=auth(fresh_env.admin)), 403, "origin_required")
        reply = web.post(
            ADMIN, headers=auth(fresh_env.admin) | {"Origin": site}, json={"subject": C}
        )
        assert reply.status_code == 201


@pytest.mark.parametrize("local", ["http://127.0.0.1:20001", "http://[::1]:20001"])
def test_changed_listener_preserves_dynamic_account_bindings(fresh_env, terminals, local):
    site = PUBLIC + ":20001"
    fresh_env.config["server"]["external_https_origin"] = site
    user = fresh_env.enroll(C, ready=True)
    descriptor = fresh_env.descriptor(C)
    fresh_env.publish(C, descriptor)
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    with TestClient(
        multiuser.create_multiuser_app(settings, listener_origin=local), base_url=local
    ) as web:
        for origin in (local, site):
            reply = web.get(
                origin + "/v1/recording-uploads", headers=auth(user) | {"Origin": origin}
            )
            assert reply.status_code == 200
        fail(web.get(ORIGIN + "/results/"), 403, "host_denied")
        fail(web.get("/results/", headers={"Origin": ORIGIN}), 403, "cross_origin_denied")
    assert descriptor["account"]["public_origin"] == ORIGIN
