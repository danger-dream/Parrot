"""AG resets through the management entry and actual loopback HTTP upstream."""
from __future__ import annotations

import asyncio
import copy
import json
import socket
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from src import config, cooldown, network, oauth_manager as om, state_db
from src.antigravity.quota import apply_request_429
from src.management_api.routers.oauth_antigravity import router
from src.management_api.routers.oauth_support import get_oauth_control_dependency
from src.management_auth import AuthMethod, Capability
from src.management_control.oauth import OAuthControl
from src.oauth import antigravity as ag, antigravity_reset as reset, quota_recovery
from src.state_store import StateStore
from src.tests.test_antigravity_package_a import _google
from src.tests.test_management_api_foundation import bearer, build_app, create_session

PREFIX = "/api/management/v1"
PROJECT = "synthetic-project"
RESET_ID = "opaque-reset"
MODEL = "gemini-4-local-model"
TRAFFIC_ONLY = "Gemini_Traffic_ONLY"
CLAIM = "/daily/v1internal:claimBankedQuotaReset"
SUMMARY = "/daily/v1internal:retrieveUserQuotaSummary"
CATALOG = "/daily/v1internal:fetchAvailableModels"
LOAD = "/daily/v1internal:loadCodeAssist"


def _utc(minutes=60):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


def _summary(*, count=2, frac=.1, **offer):
    return {
        "description": "synthetic quota", "futureSummaryField": {"arbitrary": True},
        "groups": [{"displayName": "Official grouped limit", "buckets": [
            {"bucketId": "group-1", "window": "5h", "resetTime": _utc(), "remainingFraction": frac},
            {"bucketId": "near-match", "displayName": "Not the selected bucket"},
        ]}],
        "buckets": [{"bucketId": "standalone-7", "displayName": "Official standalone scope"}],
        "bankedResets": [{"resetId": RESET_ID, "displayLabel": "Official reset", "expireTime": _utc(),
                          "claimable": True, "ineligibleReason": "FUTURE_REASON", "remainingCount": count,
                          "bucketIds": ["standalone-7", "group-1", "NEAR-MATCH"], "futureOfferField": 42, **offer}],
        "modelAvailabilities": {TRAFFIC_ONLY: {"state": "MODEL_AVAILABILITY_STATE_OPERATIONAL", "explanation": "serving"},
                                "Unknown_Model": {"state": 9001, "explanation": "future", "futureField": True}},
    }


@pytest.fixture
def scene(tmp_path, monkeypatch):
    state_db.init()
    monkeypatch.setattr(cooldown, "_entries", {})
    monkeypatch.setattr(quota_recovery, "_trials", {})
    monkeypatch.setattr(network, "_configured_proxy_chain_or_none",
                        lambda **_: [("local", SimpleNamespace(type="direct"))])
    monkeypatch.delenv("DISABLE_OAUTH_NETWORK_CALLS", raising=False)
    monkeypatch.setattr(ag, "_API_HTTP_TIMEOUT", 2)
    state = SimpleNamespace(summary=_summary(), claimed=_summary(count=1, frac=.9),
                            calls=[], hooks={}, project=PROJECT, clock=datetime.now(timezone.utc))
    state.catalog = {"models": {
        MODEL: {"quotaInfo": {"remainingFraction": .8, "resetTime": _utc()}},
        TRAFFIC_ONLY: {},
    }}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.path, body, self.headers.get("Authorization")))
            headers = {}
            if self.path in state.hooks:
                status, payload, headers = state.hooks[self.path]()
                if status is None:
                    self.close_connection = True
                    return
            elif self.path == LOAD:
                status, payload = 200, {"cloudaicompanionProject": state.project}
            elif self.path in (SUMMARY, SUMMARY.replace("/daily/", "/other/")):
                status, payload = 200, state.summary
            elif self.path == CLAIM:
                status, payload = 200, {"quotaSummary": state.claimed, "futureEnvelopeField": True}
            elif self.path == CATALOG:
                status, payload = 200, state.catalog
            else:
                status, payload = 500, {"error": {"status": "UNEXPECTED_SYNTHETIC_PATH"}}
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for name, val in headers.items():
                self.send_header(name, val)
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as upstream:
        upstream_thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        upstream_thread.start()
        state.origin = f"http://127.0.0.1:{upstream.server_port}"
        state.email = f"ag-test-{uuid.uuid4().hex}@example.invalid"
        state.key = f"antigravity:{state.email}:{PROJECT}"
        state.path = f"{PREFIX}/oauth/accounts/{state.key}/antigravity"
        config.update(lambda c: c.update(oauthAccounts=[], channels=[], oauth={"mockMode": False},
            antigravityOAuth={"enabled": True, "apiBaseUrl": state.origin + "/prod", "dailyApiBaseUrl": state.origin + "/daily",
                              "tlsFingerprint": {"enabled": False, "profile": "chrome131"}}))
        account = {"provider": "antigravity", "email": state.email, "project_id": PROJECT,
                   "access_token": "synth-access", "refresh_token": "synth-refresh", "expired": _utc(),
                   "models": [MODEL, TRAFFIC_ONLY], "enabled": True}
        om.add_account(account)
        state.state_key = om.account_state_key(om.get_account(state.key))
        app, runtime, _ = build_app(tmp_path)
        state.app, state.runtime = app, runtime
        state.control = OAuthControl(audit_sink=runtime.audit_sink, clock=lambda: state.clock)
        app.include_router(router, prefix=PREFIX, tags=["management-oauth"])
        app.dependency_overrides[get_oauth_control_dependency] = lambda: state.control
        try:
            with TestClient(app) as client:
                state.client = client
                state.headers = bearer(create_session(client))
                state.get = lambda: _ok(client.get(state.path, headers=state.headers))
                state.post = lambda suffix, body=None: client.post(state.path + suffix, json=body, headers=state.headers)
                state.refresh = lambda: _ok(state.post("/actions/refresh-status"))
                state.plan = lambda: _ok(state.post("/reset/plans", {"resetId": RESET_ID}))
                state.execute = lambda plan: state.post("/reset/execute", {"planToken": plan["planToken"]})
                state.paths = lambda: [row[0] for row in state.calls]
                yield state
        finally:
            runtime.close()
            upstream.shutdown()
            upstream_thread.join(timeout=2)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _edit(scene, **fields):
    config.update(lambda c: next(a for a in c["oauthAccounts"] if om.get_account_key(a) == scene.key).update(fields))


def _request_pause(scene, model=MODEL):
    apply_request_429(scene.state_key, model, _google("1800s", "QUOTA_EXHAUSTED"),
                      account_key=scene.key, expected_state_key=scene.state_key, base_url=scene.origin + "/daily",
                      allow_credit_retry=False)


def test_cache_absence_empty_failure_age_and_official_labels(scene, monkeypatch):
    view = scene.get()
    assert view["queryStatus"] == "notQueried" and view["snapshot"] is None and scene.calls == []
    scene.summary.pop("bankedResets")
    absent = scene.refresh()
    assert absent["queryStatus"] == "success" and absent["snapshot"]["bankedResetsState"] == "notSent"
    assert absent["snapshot"]["bankedResets"] is None
    scene.summary["bankedResets"] = []
    empty = scene.refresh()["snapshot"]
    assert empty["bankedResetsState"] == "empty" and empty["bankedResets"] == []
    scene.summary["bankedResets"] = [{"futureOnly": True}]
    assert scene.refresh()["snapshot"]["bankedResetsState"] == "invalid"
    scene.summary = _summary()
    live = scene.refresh()
    data = live["snapshot"]["bankedResets"][0]
    assert data["canPlan"] is True and data["remainingCount"] == 2
    assert data["scopeLabels"] == ["Official standalone scope", "Official grouped limit"]
    assert data["unknownScopeCount"] == 1
    assert data["ineligibleReason"] == "FUTURE_REASON"
    assert live["snapshot"]["modelAvailabilities"]["Unknown_Model"] == {"state": 9001, "explanation": "future"}
    assert len(om._raw_usage_from_flat(state_db.quota_load(scene.key))["antigravity"]["quota_groups"]) == 2
    with monkeypatch.context() as patch:
        at = state_db.now_ms()
        patch.setattr(state_db, "now_ms", lambda: at + reset.CACHE_FRESH_MS + 10)
        aged = scene.get()
        assert aged["queryStatus"] == "success" and aged["snapshot"]["stale"]
        assert aged["snapshot"]["bankedResets"][0]["blockedReason"] == "stale"
    scene.hooks[SUMMARY] = lambda: (503, {"error": {"message": "secret-never-public"}}, {})
    failed = scene.refresh()
    assert failed["queryStatus"] == "failed" and failed["queryError"] == "serverError"
    assert failed["snapshot"]["stale"] and not failed["snapshot"]["bankedResets"][0]["canPlan"]
    assert failed["snapshot"]["fetchedAt"] == live["snapshot"]["fetchedAt"]
    assert "secret-never-public" not in json.dumps(failed)
    assert scene.get() == failed and CLAIM not in scene.paths()


def test_confirmation_names_equal_buckets_by_official_group_and_counts_unmatched_scope(scene):
    scene.summary["groups"] = [
        {"displayName": label, "buckets": [{"bucketId": bucket, "displayName": "Weekly Limit Remaining"}]}
        for label, bucket in [("Gemini Models", "opaque-a"), ("Third-party Models", "opaque-b")]
    ]
    scene.summary["bankedResets"][0]["bucketIds"] = ["opaque-a", "OPAQUE-B", "opaque-b", "unnamed"]
    plan = scene.plan()
    assert plan["reset"]["scopeLabels"] == ["Gemini Models · Weekly Limit Remaining", "Third-party Models · Weekly Limit Remaining"]
    assert plan["reset"]["unknownScopeCount"] == 2
    assert scene.get()["snapshot"]["bankedResets"][0] == plan["reset"]
    scene.summary["bankedResets"][0]["bucketIds"] = ["unnamed"]
    assert scene.plan()["reset"]["scopeLabels"] == []
    assert scene.get()["snapshot"]["bankedResets"][0]["unknownScopeCount"] == 1
    assert CLAIM not in scene.paths()


@pytest.mark.parametrize("change", ["failed", "ineligible", "notSent", "expired"])
def test_plan_updates_latest_read_even_when_no_confirmation_can_be_issued(scene, change):
    assert scene.refresh()["snapshot"]["bankedResets"][0]["canPlan"] is True
    previous_usage = state_db.quota_load(scene.key)["raw_data"]
    if change == "failed":
        scene.hooks[SUMMARY] = lambda: (503, {"error": {"status": "UNAVAILABLE"}}, {})
    elif change == "ineligible":
        scene.summary["bankedResets"][0]["claimable"] = False
    elif change == "expired":
        scene.summary["bankedResets"][0]["expireTime"] = _utc(-1)
    else:
        scene.summary.pop("bankedResets")
    plan = scene.plan()
    assert not plan["available"] and not plan["planToken"]
    assert plan["reason"] == ("queryFailed" if change == "failed" else change)
    latest = scene.get()
    assert latest["queryStatus"] == ("failed" if change == "failed" else "success")
    if change == "failed":
        assert latest["queryError"] == "serverError" and latest["snapshot"]["stale"]
    if change == "notSent":
        assert latest["snapshot"]["bankedResetsState"] == "notSent" and latest["snapshot"]["bankedResets"] is None
    else:
        assert latest["snapshot"]["bankedResets"][0]["blockedReason"] == ("stale" if change == "failed" else change)
        assert not latest["snapshot"]["bankedResets"][0]["canPlan"]
    assert state_db.quota_load(scene.key)["raw_data"] == previous_usage
    assert CLAIM not in scene.paths() and CATALOG not in scene.paths() and latest["actions"] == []


def test_execute_preflight_failure_marks_old_offer_stale_without_dispatch(scene):
    plan = scene.plan()
    assert scene.get()["snapshot"]["bankedResets"][0]["canPlan"]
    scene.hooks[SUMMARY] = lambda: (503, {"error": {"status": "UNAVAILABLE"}}, {})
    assert scene.execute(plan).json()["error"]["code"] == "UPSTREAM_ERROR"
    latest = scene.get()
    assert latest["queryStatus"] == "failed" and latest["snapshot"]["stale"]
    assert not latest["snapshot"]["bankedResets"][0]["canPlan"]
    assert CLAIM not in scene.paths() and CATALOG not in scene.paths() and latest["actions"] == []


def test_confirm_success_updates_quota_and_exact_catalog_offers_only_scoped_trial(scene):
    scene.refresh()
    _request_pause(scene)
    _request_pause(scene, TRAFFIC_ONLY)
    scene.calls.clear()
    plan = scene.plan()
    assert plan["available"] and plan["reset"]["bucketIds"] == ["standalone-7", "group-1", "NEAR-MATCH"]
    assert plan["reset"]["scopeLabels"] == ["Official standalone scope", "Official grouped limit"]
    assert plan["reset"]["unknownScopeCount"] == 1
    assert scene.paths() == [LOAD, SUMMARY] and scene.get()["actions"] == []
    result = _ok(scene.execute(plan))
    assert result["status"] == "succeeded" and result["recovery"] == "evaluated"
    assert result["quotaUpdate"] == result["catalogUpdate"] == "updated"
    assert scene.paths() == [LOAD, SUMMARY, LOAD, SUMMARY, CLAIM, CATALOG]
    assert scene.calls[-2] == (CLAIM, {"project": PROJECT, "resetId": RESET_ID,
                                      "requestId": result["requestId"]}, "Bearer synth-access")
    assert scene.calls[-1][1] == {"project": PROJECT}
    view = scene.get()
    assert view["snapshot"]["bankedResets"][0]["remainingCount"] == 1 and view["actions"] == [result]
    assert state_db.quota_load(scene.key)["five_hour_util"] == 10
    assert not scene.execute(plan).is_success
    assert scene.paths().count(CLAIM) == 1
    assert scene.plan()["reason"] == "awaitingFreshCount"  # unchanged wire count isn't a new offer
    channel = SimpleNamespace(key=f"oauth:{scene.key}", state_key=scene.state_key)
    assert cooldown.is_blocked(scene.state_key, MODEL)  # no paid/test generation, still paused
    usable, trial = quota_recovery.route(channel, MODEL, claim=True)
    assert usable and trial
    assert quota_recovery.route(channel, MODEL, claim=True) == (False, None)
    assert quota_recovery.route(channel, TRAFFIC_ONLY, claim=True) == (False, None)


def _gate(scene, path, response):
    entered, release = threading.Event(), threading.Event()

    def hook():
        entered.set()
        assert release.wait(6)
        return response()

    scene.hooks[path] = hook
    return entered, release


def test_parallel_confirmed_plans_compete_at_durable_boundary(scene):
    first, second = scene.plan(), scene.plan()
    assert first["planToken"] != second["planToken"]
    preflight = threading.Barrier(2, timeout=4)

    def concurrent_read():
        preflight.wait()
        return 200, scene.summary, {}

    scene.hooks[SUMMARY] = concurrent_read
    entered, release = _gate(scene, CLAIM, lambda: (200, {"quotaSummary": scene.claimed}, {}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(scene.execute, first)
        b = pool.submit(scene.execute, second)
        try:
            assert entered.wait(4)
            assert scene.get()["actions"][0]["status"] == "pending"
            scene.hooks.pop(SUMMARY)
            assert scene.plan()["reason"] == "pending"
        finally:
            release.set()
        assert sorted([a.result(timeout=6).status_code, b.result(timeout=6).status_code]) == [200, 409]
    assert scene.paths().count(CLAIM) == 1 and len(scene.get()["actions"]) == 1


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "redirect", "malformed", "server", "bare_forbidden"])
def test_ambiguous_write_is_persistent_and_never_replayed(scene, monkeypatch, failure):
    scene.refresh()
    plan = scene.plan()
    if failure == "timeout":
        monkeypatch.setattr(ag, "_API_HTTP_TIMEOUT", .2)
        _, release = _gate(scene, CLAIM, lambda: (200, {"quotaSummary": scene.claimed}, {}))
        expected = "timeout"
    else:
        release = threading.Event()
        status, payload, headers, expected = {
            "disconnect": (None, {}, {}, "network"),
            "redirect": (307, {}, {"Location": scene.origin + "/redirect-target"}, "httpError"),
            "malformed": (200, {"notQuotaSummary": True}, {}, "invalidResponse"),
            "server": (502, {"error": {"message": "secret-request-diagnostic"}}, {}, "serverError"),
            "bare_forbidden": (403, {"error": {"message": "no structured denial"}}, {}, "forbidden"),
        }[failure]
        scene.hooks[CLAIM] = lambda: (status, payload, headers)
    try:
        result = _ok(scene.execute(plan))
    finally:
        release.set()
    assert result["status"] == "uncertain" and result["reason"] == expected
    assert result["quotaUpdate"] == "notAttempted" and "secret-request-diagnostic" not in json.dumps(result)
    assert scene.paths().count(CLAIM) == 1 and "/redirect-target" not in scene.paths() and CATALOG not in scene.paths()
    durable_path = state_db.get_store()._paths["durable"]
    _, durable = StateStore.read_snapshot(durable_path, "durable")
    assert any(result["requestId"] in json.dumps(row) for row in durable["antigravity_reset_operations"].values())
    assert scene.get()["snapshot"]["bankedResets"][0]["blockedReason"] == "uncertain"
    assert scene.plan()["reason"] == "uncertain"
    if failure == "timeout":
        state_db.close()
        state_db.init()
        scene.control = OAuthControl(clock=lambda: scene.clock)
        _edit(scene, access_token="rotated", request_base_url=scene.origin + "/other")
        assert scene.get()["actions"][0]["status"] == "uncertain"
        assert scene.plan()["reason"] == "uncertain"
    assert scene.paths().count(CLAIM) == 1


def test_journal_failure_blocks_dispatch_and_consumes_local_plan(scene, monkeypatch):
    plan = scene.plan()

    def fail(*args, **kwargs):
        raise OSError("synthetic durable store failure")

    monkeypatch.setattr(state_db, "antigravity_reset_save", fail)
    result = scene.execute(plan)
    assert result.status_code == 503 and result.json()["error"]["code"] == "SERVICE_NOT_READY"
    assert CLAIM not in scene.paths() and scene.get()["actions"] == []
    assert scene.execute(plan).status_code == 400


def test_structured_upstream_denial_is_not_reported_as_success_or_uncertain(scene):
    scene.hooks[CLAIM] = lambda: (403, {"error": {"status": "PERMISSION_DENIED", "code": 403}}, {})
    plan = scene.plan()
    result = _ok(scene.execute(plan))
    assert result["status"] == "rejected" and result["reason"] == "forbidden"
    assert result["quotaUpdate"] == "notAttempted" and scene.get()["actions"] == [result]
    assert scene.execute(plan).status_code == 400
    assert CATALOG not in scene.paths() and scene.paths().count(CLAIM) == 1


def test_success_keeps_consume_result_when_catalog_fails(scene):
    scene.refresh()
    _request_pause(scene)
    before = cooldown.get_exact_state(scene.state_key, MODEL)
    scene.hooks[CATALOG] = lambda: (503, {"error": {"message": "not a real upstream"}}, {})
    result = _ok(scene.execute(scene.plan()))
    assert result["status"] == "succeeded" and result["quotaUpdate"] == "updated"
    assert result["catalogUpdate"] == result["recovery"] == "unknown"
    assert result["reason"] == "catalogRefreshFailed"
    assert scene.get()["actions"] == [result] and scene.get()["snapshot"]["bankedResets"][0]["remainingCount"] == 1
    assert cooldown.get_exact_state(scene.state_key, MODEL) == before
    assert scene.paths().count(CATALOG) == scene.paths().count(CLAIM) == 1


@pytest.mark.parametrize("change", ["credentials", "generation", "route", "project", "not-eligible", "changed-scope", "expired", "ttl"])
def test_execute_revalidates_target_selection_and_deadline_without_writing(scene, change):
    if change == "expired":
        scene.summary["bankedResets"][0]["expireTime"] = (scene.clock + timedelta(seconds=2)).isoformat()
    plan = scene.plan()
    assert plan["available"]
    if change == "credentials":
        _edit(scene, access_token="different")
    elif change == "generation":
        _edit(scene, generationId=uuid.uuid4().hex)
    elif change == "route":
        _edit(scene, request_base_url=scene.origin + "/other")
    elif change == "project":
        scene.project += "-different"
    elif change == "not-eligible":
        scene.summary["bankedResets"][0]["claimable"] = False
    elif change == "changed-scope":
        scene.summary["bankedResets"][0]["bucketIds"] = ["unconfirmed-scope"]
    elif change in {"expired", "ttl"}:
        elapsed = 3 if change == "expired" else 301
        assert datetime.fromisoformat(plan["expiresAt"]) <= scene.clock + timedelta(seconds=elapsed)
        scene.clock += timedelta(seconds=elapsed)
    response = scene.execute(plan)
    expired = change in {"expired", "ttl"}
    assert response.status_code == (400 if expired else 409), response.text
    assert response.json()["error"]["code"] == ("INVALID_OPERATION_STATE" if expired else "REVISION_CONFLICT")
    assert CLAIM not in scene.paths() and scene.get()["actions"] == []
    repeated = scene.execute(plan)
    assert repeated.status_code == 400 and repeated.json()["error"]["code"] == "INVALID_OPERATION_STATE"


def test_reset_expiring_during_live_eligibility_read_is_not_sent(scene):
    scene.summary["bankedResets"][0]["expireTime"] = (scene.clock + timedelta(seconds=1)).isoformat()
    plan = scene.plan()

    def late_read():
        scene.clock += timedelta(seconds=2)
        return 200, scene.summary, {}

    scene.hooks[SUMMARY] = late_read
    response = scene.execute(plan)
    assert response.json()["error"]["code"] == "INVALID_OPERATION_STATE"
    assert CLAIM not in scene.paths() and scene.get()["actions"] == []


@pytest.mark.parametrize("change", ["credentials", "generation", "route", "model_refusal", "account_refusal", "manual", "auth"])
def test_late_success_records_consumption_without_overwriting_new_state(scene, change):
    old = scene.refresh()
    plan = scene.plan()
    entered, release = _gate(scene, CLAIM, lambda: (200, {"quotaSummary": scene.claimed}, {}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scene.execute, plan)
        try:
            assert entered.wait(4)
            if change == "credentials":
                _edit(scene, access_token="new-auth")
            elif change == "generation":
                _edit(scene, generationId=uuid.uuid4().hex)
            elif change == "route":
                _edit(scene, request_base_url=scene.origin + "/other")
            elif change == "model_refusal":
                _request_pause(scene)
            elif change == "account_refusal":
                om.set_disabled_by_quota(scene.key, None, observation={"source": "antigravity_account_quota",
                                                                      "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
            else:
                _edit(scene, enabled=False, disabled_reason="user" if change == "manual" else "auth_error")
        finally:
            release.set()
        result = _ok(future.result(timeout=6))
    assert result["status"] == "succeeded" and result["quotaUpdate"] == "unknown" and result["recovery"] == "unknown"
    assert scene.paths().count(CLAIM) == 1 and CATALOG not in scene.paths()
    if change in {"credentials", "generation", "route"}:
        assert scene.get()["snapshot"] is None and result["reason"] == "identityChanged"
    else:
        assert scene.get()["snapshot"] == old["snapshot"] or not scene.get()["snapshot"]["bankedResets"][0]["canPlan"]
        assert scene.get()["snapshot"]["bankedResets"][0]["remainingCount"] == 2
        assert result["reason"] == "newerQuotaState"
        if change != "model_refusal":
            assert not om.get_account(scene.key)["enabled"]
    assert scene.get()["actions"] == [result]


def test_monitor_refreshes_same_cache_and_slow_old_read_cannot_replace_claim(scene):
    assert asyncio.run(om.quota_monitor_once())[scene.email].startswith("ok:")
    assert scene.get()["snapshot"]["bankedResets"][0]["remainingCount"] == 2
    assert scene.paths() == [LOAD, SUMMARY]
    plan = scene.plan()
    old_response = copy.deepcopy(scene.summary)
    entered, release = _gate(scene, SUMMARY, lambda: (200, old_response, {}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        earlier = pool.submit(lambda: asyncio.run(om.quota_monitor_once()))
        try:
            assert entered.wait(4)
            scene.hooks.pop(SUMMARY)
            result = _ok(scene.execute(plan))
            assert result["quotaUpdate"] == "updated"
        finally:
            release.set()
        assert earlier.result(timeout=6)[scene.email] == "skipped:newer_quota_state"
    assert scene.get()["snapshot"]["bankedResets"][0]["remainingCount"] == 1
    assert state_db.quota_load(scene.key)["five_hour_util"] == 10


def test_failure_at_load_marks_previous_query_stale_in_monitor(scene):
    scene.refresh()
    scene.hooks[LOAD] = lambda: (403, {"error": {"message": "VALIDATION_REQUIRED https://example.invalid/private"}}, {})
    asyncio.run(om.quota_monitor_once())
    status = scene.get()
    assert status["queryStatus"] == "failed" and status["queryError"] == "validationRequired"
    assert status["snapshot"]["stale"] and not status["snapshot"]["bankedResets"][0]["canPlan"]
    assert "https://example.invalid/private" not in json.dumps(status)


def test_new_refusal_while_directory_in_flight_cannot_publish_recovery(scene):
    plan = scene.plan()
    entered, release = _gate(scene, CATALOG, lambda: (200, scene.catalog, {}))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scene.execute, plan)
        try:
            assert entered.wait(4)
            assert scene.get()["actions"][0]["status"] == "succeeded"
            _request_pause(scene)
            newer = cooldown.get_exact_state(scene.state_key, MODEL)
        finally:
            release.set()
        result = _ok(future.result(timeout=6))
    assert result["status"] == "succeeded" and result["quotaUpdate"] == "updated"
    assert result["catalogUpdate"] == "unknown" and result["reason"] == "newerQuotaState"
    assert cooldown.get_exact_state(scene.state_key, MODEL) == newer
    assert quota_recovery._trials == {}


def test_execute_requires_same_actor_account_and_destructive_permission(scene):
    plan = scene.plan()
    body = {"planToken": plan["planToken"]}

    def credentials(subject, capabilities):
        session = scene.runtime.sessions.issue_for_principal(subject_id=subject, auth_method=AuthMethod.MANAGEMENT_KEY,
                                                            roles=(), capabilities=capabilities)
        return bearer(session.credential)

    read_only = credentials("reader", (Capability.READ,))
    assert scene.client.get(scene.path, headers=read_only).status_code == 200
    assert scene.client.post(scene.path + "/reset/execute", headers=read_only, json=body).status_code == 403
    other = credentials("other", (Capability.DESTRUCTIVE,))
    calls = scene.paths()
    assert scene.client.post(scene.path + "/reset/execute", headers=other, json=body).status_code == 400
    wrong = scene.path.replace(scene.email, "other@example.invalid")
    assert scene.client.post(wrong + "/reset/execute", headers=scene.headers, json=body).status_code == 400
    assert scene.paths() == calls
    assert _ok(scene.execute(plan))["status"] == "succeeded"


@pytest.mark.asyncio
async def test_api_cancellation_does_not_relabel_submitted_claim_as_unsent(scene):
    plan = scene.plan()
    entered, release = _gate(scene, CLAIM, lambda: (200, {"quotaSummary": scene.claimed}, {}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=scene.app), base_url="http://testserver") as client:
        task = asyncio.create_task(client.post(scene.path + "/reset/execute", json={"planToken": plan["planToken"]},
                                               headers=scene.headers))
        try:
            async with asyncio.timeout(4):
                while not entered.is_set():
                    await asyncio.sleep(.01)
            task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert scene.get()["actions"][0]["status"] == "succeeded"
    assert scene.plan()["reason"] == "awaitingFreshCount"
    assert scene.paths().count(CLAIM) == 1


def test_httpx_ordinary_read_keeps_proxy_fallback_but_claim_does_not(scene, monkeypatch):
    # Bound but not listening: the first SOCKS route deterministically refuses connects.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        refused = f"socks5://127.0.0.1:{sock.getsockname()[1]}"
        monkeypatch.setattr(network, "_configured_proxy_chain_or_none", lambda **_: [
            ("first", SimpleNamespace(type="socks5", url=refused)), ("second", SimpleNamespace(type="direct")),
        ])
        assert scene.refresh()["queryStatus"] == "success"
        result = _ok(scene.execute(scene.plan()))
    assert scene.paths() == [LOAD, SUMMARY, LOAD, SUMMARY, LOAD, SUMMARY]
    assert result["status"] == "uncertain" and result["reason"] == "network"
    assert scene.plan()["reason"] == "uncertain"


@pytest.mark.asyncio
async def test_go_ordinary_read_keeps_route_fallback_but_claim_does_not(monkeypatch):
    from contextlib import asynccontextmanager
    from src.transports import go_tls

    routes = [("first", SimpleNamespace(type="socks5", url="socks5://127.0.0.1:1")),
              ("second", SimpleNamespace(type="direct"))]
    monkeypatch.setattr(network, "_configured_proxy_chain_or_none", lambda **_: routes)
    calls = []

    @asynccontextmanager
    async def synthetic_client(proxy, **_):
        async def request(method, url, **kwargs):
            calls.append((proxy, url))
            if proxy:
                raise httpx.ConnectTimeout("synthetic preconnect failure")
            return httpx.Response(200, json={})
        yield SimpleNamespace(request=request)

    monkeypatch.setattr(go_tls, "create_client", synthetic_client)
    args = dict(headers={}, json={}, data=None, timeout=2, proxy_purpose="oauth_antigravity", proxy_channel="oauth:fixture",
                proxy_provider="antigravity", proxy_model="")
    read_url = "https://127.0.0.1/v1internal:retrieveUserQuotaSummary"
    assert (await go_tls._routed_request("POST", read_url, **args)).status_code == 200
    claim_url = "https://127.0.0.1/v1internal:claimBankedQuotaReset"
    with pytest.raises(httpx.ConnectTimeout):
        await go_tls._routed_request("POST", claim_url, **args, single_attempt=True)
    assert calls == [(routes[0][1].url, read_url), ("", read_url), (routes[0][1].url, claim_url)]
