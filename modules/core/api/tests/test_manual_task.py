"""Explicitly confirmed extraction, from the producer's own account controls."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from ear_api.account_module_controls import AccountModuleControls
from ear_api.app import create_app
from ear_api.business import feedback_identity
from ear_api.managed_extensions import load_managed_catalog
from ear_api.upstream import GatewayError
from ear_contracts import new_id
from fastapi.testclient import TestClient

from .conftest import headers


def test_saved_interval_submission_requires_live_grants_and_is_not_execution(gateway, tmp_path):
    _, storage, config = gateway
    # An installed extraction package alone doesn't grant an action. No recording
    # package or UI, LLM route, key, ready worker or background job is required here.
    assert "activity" not in load_managed_catalog(None, ())
    candidate = load_managed_catalog(None, (), workers=("activity",))["activity"]
    catalog = {"activity": candidate}
    directory = tmp_path / "controls"
    directory.mkdir(mode=0o700)
    controls = AccountModuleControls(directory, "owner", catalog)
    app = create_app(
        config, account_controls=controls, installed_catalog=catalog, production_multiuser=True
    )
    route = "/v1/settings/module-controls/activity"
    interval = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}
    with TestClient(app) as web:
        assert "manual_task" not in web.get(route, headers=headers()).json()
        enabled = web.put(
            route,
            headers=headers(),
            json={
                "enabled": True,
                "expected_revision": 1,
                "values": {
                    "allow_model_calls": True,
                    "window_start": interval["start"],
                    "window_end": interval["end"],
                },
            },
        )
        assert enabled.status_code == 200, enabled.text
        assert enabled.json()["manual_extract_max_seconds"] == 24 * 60 * 60
        descriptor = enabled.json()["manual_task"]
        assert descriptor == {"kind": "extract", "global_revision": 1, "interval": interval}
        body = {
            "request_id": new_id(),
            "expected_revision": enabled.json()["revision"],
            "global_revision": descriptor["global_revision"],
            "confirm": True,
            "interval": interval,
        }
        submit = route + "/actions/submit"
        assert web.post(submit, json=body).status_code == 401
        assert web.post(submit, json=body, headers=headers(admin=True)).status_code == 403
        for patch, status in [
            ({"confirm": False}, 422),
            ({"confirm": "true"}, 422),
            ({"expected_revision": 1}, 409),
            ({"global_revision": 2}, 409),
            ({"account": "other"}, 422),
            ({"interval": {"start": "2026-01-01T12:00:00Z", "end": "2026-01-02T00:01:00Z"}}, 409),
            ({"interval": {"start": "2025-12-31T23:59:59Z", "end": "2026-01-01T12:00:00Z"}}, 409),
        ]:
            assert web.post(submit, json=body | patch, headers=headers()).status_code == status
        assert not storage.receipts
        reply = web.post(submit, json=body, headers=headers())
        assert reply.status_code == 202 and reply.json()["business_status"] == "pending"
        assert len(storage.receipts) == 1
        assert web.post(submit, json=body, headers=headers()).json() == reply.json()
        assert len(storage.receipts) == 1
        assert (
            web.get(f"/v1/feedback/{reply.json()['feedback_id']}/status", headers=headers()).json()[
                "status"
            ]
            == "pending"
        )
        assert (
            web.put(
                route,
                json={"enabled": False, "expected_revision": body["expected_revision"]},
                headers=headers(),
            ).status_code
            == 200
        )
        assert web.post(submit, json=body, headers=headers()).status_code == 404
        assert len(storage.receipts) == 1

    # A manifest advertising the same service cannot manufacture release approval.
    from ear_api.manual_task import saved_action

    assert saved_action(replace(candidate, trusted_worker=False), controls.snapshot(), {}) is None


@pytest.fixture
def manual_lane(gateway, tmp_path):
    _, storage, config = gateway
    catalog = {"activity": load_managed_catalog(None, (), workers=("activity",))["activity"]}
    root = tmp_path / "controls"
    root.mkdir(mode=0o700)

    # Web identity can differ from the physical storage slot name.
    def reopen(owner="owner", subject="slot"):
        controls = AccountModuleControls(root, subject, catalog, owner=owner)
        return controls, TestClient(
            create_app(
                config,
                installed_catalog=catalog,
                account_controls=controls,
                production_multiuser=True,
            )
        )

    controls, web = reopen()
    route = "/v1/settings/module-controls/activity"
    interval = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:15:00Z"}
    with web:
        values = {
            "allow_model_calls": True,
            "window_start": interval["start"],
            "window_end": interval["end"],
        }
        assert (
            web.put(
                route,
                headers=headers(),
                json={"enabled": True, "expected_revision": 1, "values": values},
            ).status_code
            == 200
        )
        bound = controls.bind_for_task("activity")()
        assert bound is not None
        yield storage, config, controls, web, bound, reopen, route, interval


def _post_body(rid, interval):
    return {
        "request_id": rid,
        "module": "extraction",
        "command": {"kind": "extract", "interval": interval},
    }


def test_preexisting_same_window_cannot_be_promoted_by_old_request_id(manual_lane):
    storage, config, controls, web, bound, _, route, interval = manual_lane
    old_id = new_id()
    # A real older API write for precisely this account and interval, before the
    # trusted worker is registered: a read proof by itself is NOT new consent.
    with TestClient(create_app(config, installed_catalog={})) as older:
        assert (
            older.post(
                "/v1/feedback", headers=headers(), json=_post_body(old_id, interval)
            ).status_code
            == 202
        )
    assert controls.confirmed_request("activity", bound) is None
    body = {
        "request_id": old_id,
        "confirm": True,
        "expected_revision": 2,
        "global_revision": 1,
        "interval": interval,
    }
    for path, payload in [
        (route + "/actions/submit", body),
        ("/v1/feedback", _post_body(old_id, interval)),
    ]:
        assert web.post(path, headers=headers(), json=payload).status_code == 409
        assert controls.confirmed_request("activity", bound) is None
    # A genuinely fresh explicit click selects its own event despite the duplicate window.
    fresh_id = new_id()
    response = web.post("/v1/feedback", headers=headers(), json=_post_body(fresh_id, interval))
    assert response.status_code == 202
    assert (
        controls.confirmed_request("activity", bound)
        == feedback_identity("owner", fresh_id)[0]
        == response.json()["feedback_id"]
    )
    assert (
        web.post(
            route + "/actions/submit", json=body | {"request_id": new_id()}, headers=headers()
        ).status_code
        == 409
    )
    assert len(storage.receipts) == 2


def test_ambiguous_ack_explicit_recovery_is_read_only_after_restart(manual_lane):
    storage, _, controls, web, bound, reopen, route, interval = manual_lane
    rid = new_id()
    fid = feedback_identity("owner", rid)[0]
    storage.fail_after_write = True
    assert (
        web.post("/v1/feedback", json=_post_body(rid, interval), headers=headers()).status_code
        == 503
    )
    assert len(storage.receipts) == 1 and controls.confirmed_request("activity", bound) is None
    commits = sum(path == "v1/batches" for _, path, _ in storage.requests)
    assert commits == 1
    other, other_web = reopen(owner="another-logical-owner")
    with other_web, pytest.raises(GatewayError, match="manual_receipt_unavailable"):
        other.confirmed_request("activity", bound)
    restored, restored_web = reopen()
    with restored_web as resume:
        row = resume.get(route, headers=headers()).json()["manual_task"]
        assert row["request_id"] == rid and "feedback_id" not in row
        assert restored.confirmed_request("activity", bound) is None
        assert (
            resume.post(
                "/v1/feedback", json=_post_body(new_id(), interval), headers=headers()
            ).status_code
            == 409
        )
        # Same explicit request recovers proof rather than a second wire send.
        response = resume.post(
            route + "/actions/submit",
            json={
                "request_id": rid,
                "expected_revision": 2,
                "global_revision": 1,
                "interval": interval,
                "confirm": True,
            },
            headers=headers(),
        )
        assert response.status_code == 202 and restored.confirmed_request("activity", bound) == fid
        assert resume.get(route, headers=headers()).json()["manual_task"]["feedback_id"] == fid
        assert sum(path == "v1/batches" for _, path, _ in storage.requests) == commits
        assert (
            resume.put(
                route, headers=headers(), json={"enabled": False, "expected_revision": 2}
            ).status_code
            == 200
        )
        assert restored.confirmed_request("activity", bound) is None
        assert (
            resume.put(
                route, headers=headers(), json={"enabled": True, "expected_revision": 3}
            ).status_code
            == 200
        )
        current = restored.bind_for_task("activity")()
        assert current is not None
        assert restored.confirmed_request("activity", current) is None
        assert (
            resume.post(
                "/v1/feedback", json=_post_body(rid, interval), headers=headers()
            ).status_code
            == 409
        )


def test_parallel_reservations_choose_one_and_crash_before_send_is_recoverable(manual_lane):
    storage, _, controls, _web, bound, reopen, route, interval = manual_lane
    barrier = Barrier(2)

    def reserve(rid):
        barrier.wait(timeout=3)
        try:
            return controls.transition_request(
                "activity",
                bound,
                owner="owner",
                request_id=rid,
                feedback_id=feedback_identity("owner", rid)[0],
                exists=False,
                confirm=False,
            ).request_id
        except GatewayError as exc:
            assert exc.code == "manual_request_conflict"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [r for r in pool.map(reserve, (new_id(), new_id())) if r]
    assert len(winners) == 1 and not storage.receipts
    restarted, resume = reopen()
    with resume:
        assert restarted.confirmed_request("activity", bound) is None
        assert (
            resume.get(route, headers=headers()).json()["manual_task"]["request_id"] == winners[0]
        )
        assert not storage.receipts
        assert (
            resume.post(
                "/v1/feedback", json=_post_body(winners[0], interval), headers=headers()
            ).status_code
            == 202
        )
        assert len(storage.receipts) == 1


def test_private_tickets_with_same_request_id_do_not_cross_accounts(manual_lane):
    _, _, owner, _, bound, reopen, _, interval = manual_lane
    other, _web = reopen(owner="another", subject="second-slot")
    from ear_api.account_module_controls import ModulePreference

    other.update(
        "activity",
        ModulePreference(
            enabled=True,
            expected_revision=1,
            values={
                "allow_model_calls": True,
                "window_start": interval["start"],
                "window_end": interval["end"],
            },
        ),
        operator=False,
    )
    other_bound = other.bind_for_task("activity")()
    assert other_bound is not None
    rid = new_id()
    left, right = (feedback_identity(who, rid)[0] for who in ("owner", "another"))
    with pytest.raises(GatewayError, match="forbidden"):
        other.transition_request(
            "activity",
            other_bound,
            owner="owner",
            request_id=rid,
            feedback_id=left,
            exists=False,
            confirm=False,
        )
    for control, scope, subject, fid in [
        (owner, bound, "owner", left),
        (other, other_bound, "another", right),
    ]:
        control.transition_request(
            "activity",
            scope,
            owner=subject,
            request_id=rid,
            feedback_id=fid,
            exists=False,
            confirm=False,
        )
    owner.transition_request(
        "activity",
        bound,
        owner="owner",
        request_id=rid,
        feedback_id=left,
        exists=True,
        confirm=True,
    )
    assert left != right
    assert owner.confirmed_request("activity", bound) == left
    assert other.confirmed_request("activity", other_bound) is None
    assert owner.confirmed_request("raw_materials", bound) is None


def test_manual_limit_is_installed_worker_metadata_not_a_grant(monkeypatch):
    from types import SimpleNamespace

    from ear_api import builtins
    from ear_api.manual_task import projected_window_seconds

    item = load_managed_catalog(None, (), workers=("activity",))["activity"]
    assert projected_window_seconds(item) == 86400
    assert projected_window_seconds(replace(item, trusted_worker=False)) is None
    assert projected_window_seconds(replace(item, external=True)) is None
    assert projected_window_seconds(None) is None
    for published, expected in ((None, None), (900, 900), ("86400", None), (86401, None)):
        provider = SimpleNamespace(saved_extract=lambda _: None)
        if published is not None:
            provider.MANUAL_EXTRACT_MAX_SECONDS = published
        monkeypatch.setattr(builtins, "provider", lambda _key, adapter=provider: adapter)
        assert projected_window_seconds(item) == expected


def test_recording_view_advertises_only_installed_backend_window(gateway, tmp_path):
    _, _, config = gateway
    root = tmp_path / "controls"
    root.mkdir(mode=0o700)
    cfg = config.model_copy(
        update={"recording_intake_root": tmp_path / "spool", "recording_intake_owner": "owner"}
    )
    for workers in ((), ("activity",)):
        catalog = load_managed_catalog(None, (), workers=workers)
        controls = AccountModuleControls(root, "owner", catalog)
        with TestClient(
            create_app(
                cfg, account_controls=controls, installed_catalog=catalog, production_multiuser=True
            )
        ) as web:
            if not workers:
                reply = web.put(
                    "/v1/settings/module-controls/recording_upload",
                    headers=headers(),
                    json={"enabled": True, "expected_revision": 1},
                )
                assert reply.status_code == 200
            view = next(
                m
                for m in web.get("/v1/web-views", headers=headers()).json()["modules"]
                if m["id"] == "recording_upload"
            )
            if workers:
                assert view["manual_extract_max_seconds"] == 86400
            else:
                assert "manual_extract_max_seconds" not in view


def test_manual_action_rejects_more_than_one_day_without_receipting(manual_lane):
    storage, _, _, web, _, _, route, _ = manual_lane
    overlong = {"start": "2026-01-01T10:00:00.000001Z", "end": "2026-01-02T10:00:00.000002Z"}
    response = web.put(
        route,
        headers=headers(),
        json={
            "enabled": True,
            "expected_revision": 2,
            "values": {
                "allow_model_calls": True,
                "window_start": overlong["start"],
                "window_end": overlong["end"],
            },
        },
    )
    # Saving a wide standing authorization scope never executes, and submitting an
    # extraction job exceeding 24h is rejected without creating any receipt.
    assert response.status_code == 200 and response.json()["manual_task"]["interval"] == overlong
    assert (
        web.post("/v1/feedback", headers=headers(), json=_post_body(new_id(), overlong)).status_code
        == 422
    )
    assert (
        web.post(
            route + "/actions/submit",
            headers=headers(),
            json={
                "request_id": new_id(),
                "expected_revision": response.json()["revision"],
                "global_revision": 1,
                "confirm": True,
                "interval": overlong,
            },
        ).status_code
        == 422
    )
    assert not storage.receipts


def test_default_wide_scope_admits_multiple_distinct_daily_jobs(gateway, tmp_path):
    _, storage, config = gateway
    catalog = {"activity": load_managed_catalog(None, (), workers=("activity",))["activity"]}
    root = tmp_path / "controls"
    root.mkdir(mode=0o700)
    controls = AccountModuleControls(root, "owner", catalog)
    route = "/v1/settings/module-controls/activity"
    day1 = {"start": "2026-10-23T00:00:00Z", "end": "2026-10-24T00:00:00Z"}
    day2 = {"start": "2026-10-24T00:00:00Z", "end": "2026-10-25T00:00:00Z"}
    with TestClient(
        create_app(
            config, account_controls=controls, installed_catalog=catalog, production_multiuser=True
        )
    ) as web:
        initial = web.get(route, headers=headers()).json()
        assert initial["values"] == {
            "allow_model_calls": False,
            "window_start": "1970-01-01T00:00:00Z",
            "window_end": "2099-12-31T23:59:59Z",
        }
        enabled = web.put(
            route,
            headers=headers(),
            json={
                "enabled": True,
                "expected_revision": 1,
                "values": {**initial["values"], "allow_model_calls": True},
            },
        )
        assert enabled.status_code == 200
        rev = enabled.json()["revision"]
        assert enabled.json()["manual_task"]["interval"] == {
            "start": "1970-01-01T00:00:00Z",
            "end": "2099-12-31T23:59:59Z",
        }
        submit = route + "/actions/submit"
        rid1 = new_id()
        r1 = web.post(
            submit,
            headers=headers(),
            json={
                "request_id": rid1,
                "expected_revision": rev,
                "global_revision": 1,
                "confirm": True,
                "interval": day1,
            },
        )
        assert r1.status_code == 202
        fid1 = r1.json()["feedback_id"]
        # Microsecond-equivalent duplicate interval or mutated interval on same request_id fails.
        dup_day1 = {
            "start": "2026-10-23T00:00:00.000000Z",
            "end": "2026-10-24T00:00:00.000000Z",
        }
        assert (
            web.post(
                submit,
                headers=headers(),
                json={
                    "request_id": new_id(),
                    "expected_revision": rev,
                    "global_revision": 1,
                    "confirm": True,
                    "interval": dup_day1,
                },
            ).status_code
            == 409
        )
        assert (
            web.post(
                submit,
                headers=headers(),
                json={
                    "request_id": rid1,
                    "expected_revision": rev,
                    "global_revision": 1,
                    "confirm": True,
                    "interval": day2,
                },
            ).status_code
            == 409
        )
        # Distinct <=24h Day 2 succeeds under the same account_revision!
        rid2 = new_id()
        r2 = web.post("/v1/feedback", headers=headers(), json=_post_body(rid2, day2))
        assert r2.status_code == 202
        fid2 = r2.json()["feedback_id"]
        bound = controls.bind_for_task("activity")()
        assert bound is not None
        assert controls.confirmed_requests("activity", bound) == (fid1, fid2)
        assert controls.confirmed_request("activity", bound) == fid2
        # Historical Day 1 retry remains idempotent without demoting Day 2.
        retry1 = web.post(
            submit,
            headers=headers(),
            json={
                "request_id": rid1,
                "expected_revision": rev,
                "global_revision": 1,
                "confirm": True,
                "interval": day1,
            },
        )
        assert retry1.status_code == 202 and retry1.json()["feedback_id"] == fid1
        detail = web.get(route, headers=headers()).json()["manual_task"]
        assert detail["feedback_id"] == fid2 and detail["requested_interval"] == day2
        assert len(storage.receipts) == 2

    # Retired activation IDs stay blocked across multiple subsequent activation rotations.
    worker = catalog["activity"]
    for idx, nonce in enumerate(("1" * 32, "2" * 32), start=1):
        rot_cat = {"activity": replace(worker, activation_id=nonce)}
        rot_ctrl = AccountModuleControls(root, "owner", rot_cat)
        with TestClient(
            create_app(
                config,
                account_controls=rot_ctrl,
                installed_catalog=rot_cat,
                production_multiuser=True,
            )
        ) as rot_web:
            day_n = {
                "start": f"2026-11-0{idx}T00:00:00Z",
                "end": f"2026-11-0{idx + 1}T00:00:00Z",
            }
            assert (
                rot_web.post(
                    "/v1/feedback", headers=headers(), json=_post_body(new_id(), day_n)
                ).status_code
                == 202
            )
            # rid1 from two activations ago must still be rejected.
            assert (
                rot_web.post(
                    "/v1/feedback", headers=headers(), json=_post_body(rid1, day1)
                ).status_code
                == 409
            )


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("rotate", [False, True])
def test_retry_after_reservation_before_storage_is_bound_to_activation(
    manual_lane, tmp_path, monkeypatch, legacy, rotate
):
    storage, config, _, _, _, _, route, interval = manual_lane
    worker = load_managed_catalog(None, (), workers=("activity",))["activity"]

    def reopen(nonce):
        catalog = {"activity": replace(worker, activation_id=nonce)}
        controls = AccountModuleControls(tmp_path / "controls", "slot", catalog, owner="owner")
        return controls, TestClient(
            create_app(
                config,
                installed_catalog=catalog,
                account_controls=controls,
                production_multiuser=True,
            )
        )

    def send(web, rid):
        if legacy:
            return web.post("/v1/feedback", json=_post_body(rid, interval), headers=headers())
        body = {
            "request_id": rid,
            "expected_revision": 2,
            "global_revision": 1,
            "confirm": True,
            "interval": interval,
        }
        return web.post(route + "/actions/submit", json=body, headers=headers())

    def offline(*args):
        raise GatewayError(503, "storage_unavailable")

    retry = new_id()
    controls, first = reopen("a" * 32)
    bound = controls.bind_for_task("activity")()
    assert bound is not None
    with first, monkeypatch.context() as patch:
        patch.setattr("ear_api.manual_task.submit_feedback", offline)
        assert send(first, retry).status_code == 503
        ticket = controls.manual_ticket("activity", bound)
        assert ticket and ticket.state == "reserved" and not storage.receipts
    controls, restarted = reopen(("b" if rotate else "a") * 32)
    with restarted:
        if rotate:
            assert send(restarted, retry).status_code == 409
            assert not storage.receipts and controls.manual_ticket("activity", bound) is None
            retry = new_id()
        response = send(restarted, retry)
        assert response.status_code == 202 and len(storage.receipts) == 1
        assert controls.confirmed_request("activity", bound) == response.json()["feedback_id"]
