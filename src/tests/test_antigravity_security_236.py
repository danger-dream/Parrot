"""End-to-end security & 2.36.0 alignment regression tests for Antigravity."""
from __future__ import annotations

import asyncio
import gzip
import json
import pathlib
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from src.antigravity import argon, quota as ag_quota, request_context
from src.oauth import antigravity as ag_provider
from src.providers import registry as provider_registry
from src.tests.test_antigravity_oauth import _add_ag_account, _import_modules, _setup
from src.transports import go_tls


def _parse_ch_alpn(buf: bytes) -> list[str]:
    rl = int.from_bytes(buf[3:5], "big")
    rec = buf[5 : 5 + rl]
    p = 4 + 2 + 32
    p += 1 + rec[p]
    p += 2 + int.from_bytes(rec[p : p + 2], "big")
    p += 1 + rec[p]
    ext_len = int.from_bytes(rec[p : p + 2], "big")
    p += 2
    end = p + ext_len
    exts = {}
    while p + 4 <= min(end, len(rec)):
        et = int.from_bytes(rec[p : p + 2], "big")
        el = int.from_bytes(rec[p + 2 : p + 4], "big")
        p += 4
        exts[et] = rec[p : p + el]
        p += el
    alpn = []
    if 16 in exts:
        e16 = exts[16]
        q = 2
        while q < len(e16):
            n = e16[q]
            alpn.append(e16[q + 1 : q + 1 + n].decode("latin1"))
            q += 1 + n
    return alpn


@pytest.mark.asyncio
async def test_go_tls_236_alpn_wire_headers_gzip_and_account_isolation(monkeypatch):
    from src.tests.conftest import _ORIG_TO_THREAD
    monkeypatch.setattr(asyncio, "to_thread", _ORIG_TO_THREAD)

    with tempfile.TemporaryDirectory() as td:
        cert = pathlib.Path(td) / "cert.pem"
        key = pathlib.Path(td) / "key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key), "-out", str(cert), "-days", "1",
                "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(str(cert), str(key))
        ssl_ctx.set_alpn_protocols(["h2", "http/1.1"])

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(16)
        srv.settimeout(0.5)

        conn_count = [0]
        offered_alpns = []
        seen_reqs = []
        stop_ev = threading.Event()

        def handle(conn, cid):
            try:
                raw_ch = conn.recv(4096, socket.MSG_PEEK)
                offered_alpns.append(_parse_ch_alpn(raw_ch))
                tls = ssl_ctx.wrap_socket(conn, server_side=True)
                tls.settimeout(2.0)
                f = tls.makefile("rb")
                while not stop_ev.is_set():
                    line = f.readline()
                    if not line:
                        break
                    req_line = line.decode("latin1").strip()
                    hdrs = {}
                    while True:
                        hl = f.readline()
                        if not hl or hl in (b"\r\n", b"\n"):
                            break
                        k, v = hl.decode("latin1").split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                    cl = int(hdrs.get("content-length", "0"))
                    if cl:
                        f.read(cl)
                    seen_reqs.append((cid, tls.selected_alpn_protocol(), req_line, hdrs))
                    gz = gzip.compress(b'{"ok":true}')
                    tls.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        f"Content-Encoding: gzip\r\nContent-Length: {len(gz)}\r\n\r\n".encode()
                        + gz
                    )
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

        def accept_loop():
            while not stop_ev.is_set():
                try:
                    c, _ = srv.accept()
                    conn_count[0] += 1
                    threading.Thread(target=handle, args=(c, conn_count[0]), daemon=True).start()
                except socket.timeout:
                    continue
                except OSError:
                    break

        t = threading.Thread(target=accept_loop, daemon=True)
        t.start()

        orig_init = go_tls.GoTLSTransport.__init__

        def init_with_ca(self, *a, **kw):
            kw["ca_pem"] = cert.read_text()
            return orig_init(self, *a, **kw)

        monkeypatch.setattr(go_tls.GoTLSTransport, "__init__", init_with_ca)
        try:
            url = httpx.URL(f"https://127.0.0.1:{port}/v1internal:streamGenerateContent?alt=sse")
            headers_a = {
                "authorization": "Bearer TOKEN_A",
                "content-type": "application/json",
                "user-agent": ag_provider.request_user_agent(),
                "accept-encoding": "gzip",
            }
            headers_b = {**headers_a, "authorization": "Bearer TOKEN_B"}

            for scope, hdrs in (
                ("oauth:antigravity:A", headers_a),
                ("oauth:antigravity:A", headers_a),
                ("oauth:antigravity:B", headers_b),
            ):
                cli = await go_tls.acquire_pooled_client(
                    route_type="direct", connector=None, target_url=url,
                    timeout=httpx.Timeout(3.0), connect_timeout=3.0,
                    byte_counter=None, late_timing=None, account_scope=scope,
                )
                try:
                    resp = await cli.post(str(url), headers=hdrs, content=b"{}")
                    assert resp.json() == {"ok": True}
                    assert resp.http_version == "HTTP/1.1"
                finally:
                    await cli.aclose()
        finally:
            go_tls.invalidate_client_pool()
            stop_ev.set()
            srv.close()
            t.join(timeout=2)

    assert offered_alpns == [["http/1.1"], ["http/1.1"]]
    assert conn_count[0] == 2
    assert seen_reqs[0][0] == seen_reqs[1][0]
    assert seen_reqs[2][0] != seen_reqs[0][0]
    for _cid, alpn, req_line, hdrs in seen_reqs:
        assert alpn == "http/1.1"
        assert req_line.endswith("HTTP/1.1")
        assert set(hdrs.keys()) == {
            "host", "user-agent", "content-length",
            "authorization", "content-type", "accept-encoding",
        }
        assert hdrs["accept-encoding"] == "gzip"


@pytest.mark.asyncio
async def test_236_labels_argon_uppercase_system_role_and_onboard_camel_case(monkeypatch):
    m = _import_modules()
    _setup(m)
    ag, om = m["ag"], m["oauth_manager"]
    model = "gemini-4-argon-medium"
    ak = _add_ag_account(om, models=[model], account_model_catalog={
        "antigravityGenerationBaseUrl": ag.daily_api_base_url(),
        "models": [{"id": model, "antigravitySources": [
            {"baseUrl": ag.daily_api_base_url(), "modelEnum": "MODEL_PLACEHOLDER_M418", "maxOutputTokens": 65536},
        ]}],
    })
    async def fake_token(*a, **k): return "tok"
    monkeypatch.setattr(om, "ensure_channel_token", fake_token)
    ch = m["AntigravityOAuthChannel"](om.get_account(ak))
    req = await ch.build_upstream_request(
        {"model": model, "_api_key_name": "k1", "prompt_cache_key": "conv-1", "input": "hi"},
        model, ingress_protocol="responses",
    )
    wire = json.loads(req.body)
    labels = wire["request"]["labels"]
    assert labels["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_INTERACTIVE_CASCADE"
    assert len(labels) == 10
    assert wire["request"]["generationConfig"]["thinkingConfig"] == {
        "includeThoughts": True, "thinkingLevel": "MEDIUM",
    }
    assert wire["request"]["systemInstruction"]["role"] == "user"
    assert "accept" not in {k.lower() for k in req.headers}
    assert req.headers["accept-encoding"] == "gzip"

    # onboardUser camelCase + no Node UA / X-Goog-Api-Client
    captured = {}

    def fake_request_sync(method, url, *, json=None, headers=None, **kwargs):
        captured.update(method=method, url=url, json=json, headers=headers)
        return SimpleNamespace(status_code=200, content=b"{}", json=lambda: {"done": True, "response": {"cloudaicompanionProject": {"id": "p-1"}}})

    monkeypatch.setattr(ag, "_mock_mode_enabled", lambda: False)
    monkeypatch.setattr(ag, "request_sync", fake_request_sync)
    assert ag.onboard_user_sync("tok", "free-tier") == "p-1"
    assert captured["json"] == {
        "tierId": "free-tier",
        "metadata": {
            "ideType": "ANTIGRAVITY",
            "ideVersion": ag.DEFAULT_HUB_VERSION,
            "ideName": "antigravity",
        },
    }
    hlow = {k.lower(): v for k, v in captured["headers"].items()}
    assert "x-goog-api-client" not in hlow
    assert "google-api-nodejs-client" not in hlow["user-agent"].lower()
    assert "accept" not in hlow
    assert hlow["accept-encoding"] == "gzip"

    # userinfo GET has no Content-Type and no Accept
    ui_cap = {}

    def fake_ui_req(method, url, *, headers=None, **kwargs):
        ui_cap.update(method=method, headers=headers)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"email": "a@example.com"})

    monkeypatch.setattr(ag, "request_sync", fake_ui_req)
    assert ag.fetch_userinfo_sync("tok")["email"] == "a@example.com"
    ui_low = {k.lower(): v for k, v in ui_cap["headers"].items()}
    assert "content-type" not in ui_low and "accept" not in ui_low
    assert ui_low["accept-encoding"] == "gzip"


@pytest.mark.asyncio
async def test_validation_required_freezes_whole_account_and_skips_background_polling(monkeypatch):
    m = _import_modules()
    _setup(m)
    from src import cooldown as cd
    cd.clear_all()
    om = m["oauth_manager"]
    ak = _add_ag_account(om, models=["gemini-4-neon-high", "gemini-4-carbon-high"])
    ch_key = f"oauth:{ak}"
    raw = json.dumps({
        "error": {
            "code": 403,
            "message": "Verify your account",
            "status": "PERMISSION_DENIED",
            "details": [{
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "VALIDATION_REQUIRED",
                "domain": "cloudcode-pa.googleapis.com",
            }],
        }
    })
    ag_quota.apply_request_429(
        ch_key, "gemini-4-neon-high", raw,
        account_key=ak, http_status=403,
    )
    acc_state = cd.get_exact_state(ch_key, cd.ACCOUNT_SCOPE)
    assert acc_state is not None and acc_state["cooldown_until"] == -1
    assert cd.is_blocked(ch_key, "gemini-4-neon-high")
    assert cd.is_blocked(ch_key, "gemini-4-carbon-high")
    assert ag_quota.is_account_validation_blocked(ak)

    # Even 20 minutes later, still blocked (no 15-minute auto retry).
    monkeypatch.setattr(cd, "_now_ms", lambda: int((time.time() + 1200) * 1000))
    assert cd.is_blocked(ch_key, "gemini-4-neon-high")
    assert cd.is_blocked(ch_key, "gemini-4-carbon-high")

    # Background quota monitor & access refresh must skip this account completely.
    fetch_calls = []

    async def fail_if_called(*a, **k):
        fetch_calls.append(a)
        raise AssertionError("validation-blocked account must not be polled")

    monkeypatch.setattr(om, "_monitor_quota_usage", fail_if_called)
    monkeypatch.setattr(om, "fetch_usage_snapshot", fail_if_called)
    result = await om.quota_monitor_once(scheduled=True)
    email = om.get_account(ak)["email"]
    assert result[email] == "skipped:validation_required"
    assert await om.ensure_quota_fresh(ak) is False
    assert fetch_calls == []


@pytest.mark.asyncio
async def test_no_anchor_multiturn_chain_restart_step_and_quota_poll_floor(monkeypatch):
    m = _import_modules()
    _setup(m)
    from src import cooldown as cd
    cd.clear_all()
    ag, om = m["ag"], m["oauth_manager"]
    request_context.clear_for_tests()
    model = "gemini-4-carbon-medium"
    ak = _add_ag_account(om, models=[model], account_model_catalog={
        "antigravityGenerationBaseUrl": ag.daily_api_base_url(),
        "models": [{"id": model, "antigravitySources": [
            {"baseUrl": ag.daily_api_base_url(), "modelEnum": "MODEL_PLACEHOLDER_M437", "maxOutputTokens": 262144},
        ]}],
    })
    async def fake_token(*a, **k): return "tok"
    monkeypatch.setattr(om, "ensure_channel_token", fake_token)
    ch = m["AntigravityOAuthChannel"](om.get_account(ak))

    # Turn 1: Chat ingress without any prompt_cache_key or session_id
    req1 = await ch.build_upstream_request(
        {"model": model, "_api_key_name": "chat-client", "messages": [{"role": "user", "content": "turn 1"}]},
        model, ingress_protocol="chat",
    )
    w1 = json.loads(req1.body)
    assert w1["requestId"].endswith("/1")
    assert w1["request"]["labels"]["last_step_index"] == "0"
    raw_resp = json.dumps({"response": {"candidates": [
        {"content": {"role": "model", "parts": [{"text": "reply 1"}]}, "finishReason": "STOP"},
    ]}}).encode()
    await provider_registry.restore_response_bytes(ch, raw_resp, translator_ctx=req1.translator_ctx)

    # Turn 2: Same Chat client continues without anchor -> MUST reuse cascade/sessionId and advance step!
    req2 = await ch.build_upstream_request(
        {
            "model": model,
            "_api_key_name": "chat-client",
            "messages": [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
                {"role": "user", "content": "turn 2"},
            ],
        },
        model, ingress_protocol="chat",
    )
    w2 = json.loads(req2.body)
    assert w2["request"]["labels"]["cascade_id"] == w1["request"]["labels"]["cascade_id"]
    assert w2["request"]["sessionId"] == w1["request"]["sessionId"]
    assert w2["requestId"].endswith("/3")
    assert w2["request"]["labels"]["last_step_index"] == "2"

    # Different tenant with identical history must NOT share session
    req_other = await ch.build_upstream_request(
        {
            "model": model,
            "_api_key_name": "other-client",
            "messages": [
                {"role": "user", "content": "turn 1"},
                {"role": "assistant", "content": "reply 1"},
                {"role": "user", "content": "turn 2"},
            ],
        },
        model, ingress_protocol="chat",
    )
    w_other = json.loads(req_other.body)
    assert w_other["request"]["labels"]["cascade_id"] != w1["request"]["labels"]["cascade_id"]
    # And even on a brand-new session after restart/expiry, long history never sends step=1!
    assert not w_other["requestId"].endswith("/1")
    assert int(w_other["request"]["labels"]["last_step_index"]) >= 2

    # Simulate process restart: clear memory, resume 6-turn history -> never step=1
    request_context.clear_for_tests()
    long_msgs = []
    for i in range(4):
        long_msgs.append({"role": "user", "content": f"q{i}"})
        long_msgs.append({"role": "assistant", "content": f"a{i}"})
    long_msgs.append({"role": "user", "content": "q_final"})
    req_restart = await ch.build_upstream_request(
        {"model": model, "_api_key_name": "chat-client", "messages": long_msgs},
        model, ingress_protocol="chat",
    )
    w_restart = json.loads(req_restart.body)
    assert int(w_restart["requestId"].rsplit("/", 1)[1]) >= 9
    assert int(w_restart["request"]["labels"]["last_step_index"]) >= 8

    # Healthy Antigravity accounts skip scheduled polling; paused accounts keep the 300s floor.
    clock = [1000.0]
    monkeypatch.setattr(om.time, "monotonic", lambda: clock[0])
    om._DUE_QUOTA_REFRESH_AT.clear()
    calls = []

    async def fake_monitor(key, acc, **kw):
        calls.append(key)
        return {}, {"utils": [], "action": "still_over_quota", "hit_windows": [], "disabled_until": None}

    monkeypatch.setattr(om, "_monitor_quota_usage", fake_monitor)
    email = om.get_account(ak)["email"]
    r_healthy = await om.quota_monitor_once(scheduled=True)
    assert r_healthy[email] == "skipped:antigravity_healthy"
    assert calls == []
    om.set_disabled_by_quota(ak, None, observation={"source": "antigravity_account_quota",
                                                    "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    r1 = await om.quota_monitor_once(scheduled=True)
    assert r1[email] == "still_over_quota"
    clock[0] += 60.0  # 60s < 300s floor -> must throttle
    r2 = await om.quota_monitor_once(scheduled=True)
    assert r2[email] == "throttled"
    assert len(calls) == 1
    clock[0] += 250.0  # total 310s >= 300s -> allowed
    r3 = await om.quota_monitor_once(scheduled=True)
    assert r3[email] == "still_over_quota"
    assert len(calls) == 2


def _validation_freeze(om, key):
    expected = om.account_state_key(om.get_account(key))
    ag_quota.apply_request_429(expected, "fixture-model", {"error": {"status": "VALIDATION_REQUIRED"}},
                              account_key=key, expected_state_key=expected, http_status=403)
    return expected


@pytest.mark.asyncio
async def test_validation_freeze_rechecks_waiting_access_refresh(monkeypatch):
    from src import cooldown
    m = _import_modules()
    _setup(m)
    om = m["oauth_manager"]
    m["config"].update(lambda cfg: cfg.update(quotaMonitor={"enabled": False}))
    key = _add_ag_account(om, email="waiting-access@example.test")
    calls = []

    async def fetch(*a, **k):
        calls.append(1)
        return {"antigravity": {"known": False}}

    monkeypatch.setattr(om, "fetch_usage_snapshot", fetch)
    # Antigravity never runs background access-triggered quota fetches.
    assert not await om.ensure_quota_fresh(key)
    assert calls == []
    # Even when paused and frozen during a token/probe wait, validation freeze blocks recovery.
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                     "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    expected = _validation_freeze(om, key)
    assert list((await om.quota_monitor_once(scheduled=True)).values()) == ["skipped:validation_required"]
    assert calls == []
    cooldown.clear(expected, cooldown.ACCOUNT_SCOPE, notify_recovered=False)
    assert list((await om.quota_monitor_once(scheduled=True)).values()) == ["quota_unknown_keep_disabled"]
    assert calls == [1]


@pytest.mark.asyncio
async def test_validation_freeze_rechecks_automatic_usage_after_token_wait(monkeypatch):
    m = _import_modules()
    _setup(m)
    om, ag = m["oauth_manager"], m["ag"]
    key = _add_ag_account(om, email="waiting-token@example.test")
    om.set_disabled_by_quota(key, None, observation={"source": "antigravity_account_quota",
                                                     "reason": "INSUFFICIENT_G1_CREDITS_BALANCE"})
    token_started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def token(*a, **k):
        token_started.set()
        await release.wait()
        return om.get_account(key)["access_token"]

    async def fetch(*a, **k):
        calls.append(1)
        return {"antigravity": {"known": False}}

    monkeypatch.setattr(om, "ensure_valid_token", token)
    monkeypatch.setattr(ag, "fetch_usage", fetch)
    task = asyncio.create_task(om.quota_monitor_once(scheduled=True))
    await asyncio.wait_for(token_started.wait(), 2)
    _validation_freeze(om, key)
    release.set()
    assert list((await task).values()) == ["skipped:validation_required"]
    assert calls == [] and m["state_db"].quota_load(key) is None


@pytest.mark.asyncio
async def test_validation_freeze_stops_automatic_token_and_model_sync(monkeypatch):
    m = _import_modules()
    _setup(m)
    om = m["oauth_manager"]
    key = _add_ag_account(om, email="job-freeze@example.test")
    _validation_freeze(om, key)
    monkeypatch.setattr(om, "_has_pending_refresh", lambda *a: True)
    calls = []

    async def token(*a, **k):
        calls.append("token")
        return "fixture-at"

    async def catalog(*a, **k):
        calls.append("catalog")
        return {"action": "unchanged"}

    async def usage(*a, **k):
        calls.append("usage")
        return {}

    monkeypatch.setattr(om, "force_refresh", token)
    monkeypatch.setattr(om, "refresh_account_models", catalog)
    monkeypatch.setattr(om, "fetch_usage_snapshot", usage)
    assert list((await om.proactive_refresh_once()).values()) == ["skipped:validation_required"]
    assert (await om.oauth_model_sync_once(force=True))[0]["action"] == "skipped:validation_required"
    assert calls == []


def test_validation_freeze_and_credit_recovery_preserve_manual_and_rule_blocks():
    from src import cooldown
    m = _import_modules()
    _setup(m)
    om = m["oauth_manager"]
    key = _add_ag_account(om, email="manual-rule@example.test")
    state_key = om.account_state_key(om.get_account(key))
    cooldown.record_error(state_key, cooldown.ACCOUNT_SCOPE, "operator freeze", cooldown_until=-1)
    frozen = cooldown.get_exact_state(state_key, cooldown.ACCOUNT_SCOPE)
    _validation_freeze(om, key)
    assert cooldown.get_exact_state(state_key, cooldown.ACCOUNT_SCOPE) == frozen
    marker = json.dumps({"error": {"code": ag_quota.CATALOG_PAUSE}})
    until = int(time.time() * 1000) + 60000
    cooldown.record_quota_pause(state_key, "rule", marker, cooldown_until=until, rule_id="fixture-rule")
    cooldown.record_quota_pause(state_key, "quota", marker, cooldown_until=until)
    cooldown.record_error(state_key, "other", "read_timeout", cooldown_until=until)
    assert ag_quota.clear_quota_pauses_for_credits(key) == 1
    assert cooldown.get_exact_state(state_key, "quota") is None
    assert cooldown.get_exact_state(state_key, "rule")["rule_id"] == "fixture-rule"
    assert cooldown.get_exact_state(state_key, "other") is not None
    assert cooldown.get_exact_state(state_key, cooldown.ACCOUNT_SCOPE) == frozen
