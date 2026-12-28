import asyncio, contextlib, json, os, sys, time
from collections import Counter

sys.path.insert(0, "/app")
from src.transports.http import HttpStreamRequest
os.environ["AGY_TRANSPORT_INSECURE"] = "1"

from src import config as _cfg
_cfg.get()
from src.channel.agy_acp_cli_channel import AgyAcpCliChannel

entries = {e["name"]: e for e in _cfg.get().get("channels", []) if e.get("customBackend") == "agy-acp-cli"}

async def consume_full(up):
    chunks = []
    req = HttpStreamRequest(connect_timeout=10, read_timeout=600, method=up.method, url=up.url, headers=up.headers, content=up.body)
    async with up.stream_context_hook(req, None) as resp:
        async for b in resp.aiter_bytes():
            chunks.append(b)
        return resp.status_code, b"".join(chunks)

async def main():
    passed, failed = [], []
    def check(name, cond, detail=""):
        if cond:
            passed.append(name); print("PASS", name, flush=True)
        else:
            failed.append((name, detail)); print("FAIL", name, detail, flush=True)

    # ---- Test 1: Session isolation by API key & conversation anchor + concurrent ACL dedup + counter ----
    ch = AgyAcpCliChannel({**entries["agy-client-only"], "name": "iso-test", "models": [{"real": "gemini-3.1-pro-low", "alias": "m"}]})

    # Intercept URLs/bodies at TCP level via a counting proxy? Easier: wrap agy_transport.open_agy_stream in a recording proxy
    real_open = mod_open = __import__("src.channel.agy_transport", fromlist=["open_agy_stream"]).open_agy_stream
    sent_records = []
    active_streams = {"n": 0}

    class _Wrap:
        def __init__(self, cm):
            self.cm = cm
        async def __aenter__(self):
            resp = await self.cm.__aenter__()
            return resp
        async def __aexit__(self, *a):
            return await self.cm.__aexit__(*a)

    import src.channel.agy_acp_cli_channel as chmod
    real_open_ref = chmod.agy_transport.open_agy_stream

    def tracking_open(request, **kw):
        u = request.url if hasattr(request, "url") else request["url"]
        hdrs = request.headers if hasattr(request, "headers") else request.get("headers", {})
        if isinstance(hdrs, list):
            hdrs = {k.lower(): v for k, v in hdrs}
        hdrs_l = {k.lower(): v for k, v in (hdrs.items() if hasattr(hdrs, "items") else hdrs)}
        b_raw = request.content if hasattr(request, "content") else request.get("body", b"")
        bj = json.loads(bytes(b_raw) or b"{}")
        is_acl = ":writeTrajectoryAcls" in str(u)
        sent_records.append({"t": time.monotonic(), "acl": is_acl, "traj": bj.get("trajectoryId") if is_acl else bj.get("request", {}).get("labels", {}).get("trajectory_id"),
                             "cascade": None if is_acl else bj.get("request", {}).get("labels", {}).get("cascade_id"),
                             "req_id_lbl": None if is_acl else bj.get("request", {}).get("labels", {}).get("request_id"),
                             "pid_marker": None if is_acl else bj.get("request", {}).get("contents", [{}])[0].get("parts", [{}])[0].get("text", "")[:80]})
        # Simulate concurrent inflight tracking by wrapping returned response stream read
        return real_open_ref(request, **kw)

    chmod.agy_transport.open_agy_stream = tracking_open

    # 20 concurrent requests to the SAME conversation (same API key, same prompt_cache_key)
    b_base = {"_parrot_api_key_name": "keyA", "model": "m", "max_tokens": 16, "prompt_cache_key": "shared-conv-1", "messages": [{"role": "user", "content": "concurrent same session"}]}
    async def build_and_run(k):
        body = {**b_base, "messages": [{"role": "user", "content": f"concurrent same session msg {k}"}], "metadata": {"user_id": "shared-user-A"}}
        up = await ch.build_upstream_request(body, "gemini-3.1-pro-low", ingress_protocol="anthropic")
        return await consume_full(up)

    results = await asyncio.gather(*[build_and_run(i) for i in range(20)])
    check("P1 20 concurrent requests all succeed (200)", all(r[0] == 200 for r in results), str([r[0] for r in results]))

    trajs = {r["traj"] for r in sent_records if not r["acl"]}
    cascades = {r["cascade"] for r in sent_records if not r["acl"]}
    acl_trajs = [r["traj"] for r in sent_records if r["acl"]]
    req_counters = sorted(int(r["req_id_lbl"].split("-")[-1]) for r in sent_records if not r["acl"])
    print("unique trajectories:", trajs, "ACL writes:", len(acl_trajs), "request_id counters:", req_counters)

    check("P1 same (API key, prompt_cache_key) shares one trajectory & cascade_id", len(trajs) == 1 and len(cascades) == 1, f"{trajs} {cascades}")
    check("P1 concurrent ACL deduplicated to EXACTLY 1 write", len(acl_trajs) == 1, str(acl_trajs))
    check("P1 request_counter produces distinct sequential labels 0..19 (no conflict)", req_counters == list(range(20)), str(req_counters))

    # Different API key with the SAME prompt_cache_key -> different trajectory (cross-caller isolation)
    sent_records.clear()
    # Simulate different caller principal via _parrot_api_key_name embedded by Parrot ingress
    up_a = await ch.build_upstream_request({"model": "m", "_parrot_api_key_name": "keyA", "prompt_cache_key": "same-k", "messages": [{"role": "user", "content": "A"}]}, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    await consume_full(up_a)
    up_b = await ch.build_upstream_request({"model": "m", "_parrot_api_key_name": "keyB", "prompt_cache_key": "same-k", "messages": [{"role": "user", "content": "B"}]}, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    await consume_full(up_b)
    t_two = [r["traj"] for r in sent_records if not r["acl"]]
    check("P1 different API keys with identical prompt_cache_key get DIFFERENT trajectories", len(set(t_two)) == 2, str(t_two))

    # Bounded cache test (maxSessions=32, send 50 distinct anchors -> pool size <= 32)
    ch_small = AgyAcpCliChannel({**entries["agy-client-only"], "name": "small-cache", "maxSessions": 32, "models": [{"real": "gemini-3.1-pro-low", "alias": "m"}]})
    for i in range(50):
        up = await ch_small.build_upstream_request({"model": "m", "_parrot_api_key_name": "k", "prompt_cache_key": f"unique-{i}", "messages": [{"role": "user", "content": f"u{i}"}]}, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    check("P1 session pool bounded by maxSessions=32", len(ch_small._conv_pool) <= 32, str(len(ch_small._conv_pool)))

    sent_records.clear()
    retry_bodies = []
    # Production failover shares one RequestContext for all attempts of a request.
    from src.antigravity.request_context import ensure_context
    retry_body = ensure_context({"model": "m", "_parrot_api_key_name": "retry-key", "prompt_cache_key": "retry-conv",
                                 "messages": [{"role": "user", "content": "retry me exact"}]})
    for _ in range(3):
        up_r = await ch.build_upstream_request(dict(retry_body), "gemini-3.1-pro-low", ingress_protocol="anthropic")
        retry_bodies.append(json.loads(up_r.body))
    steps_retry = [int(b["requestId"].split("/")[-1]) for b in retry_bodies]
    lbls_retry = [b["request"]["labels"]["request_id"] for b in retry_bodies]
    last_steps_retry = [b["request"]["labels"]["last_step_index"] for b in retry_bodies]
    print("retry steps:", steps_retry, "label ids:", lbls_retry, "last_steps:", last_steps_retry)
    check("P1 same-request retry keeps labels.request_id suffix and increments step/last_step_index",
          len(set(lbls_retry)) == 1 and steps_retry == [s0 + 0, s0 + 1, s0 + 2] if (s0 := steps_retry[0]) else False, f"{steps_retry} {lbls_retry}")

    # ---- Test 2: Client cancellation closes Go in-flight HTTP stream promptly ----
    sent_records.clear()
    up_cancel = await ch.build_upstream_request({"model": "m", "messages": [{"role": "user", "content": "hang test stream"}]}, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    t_cancel_start = time.monotonic()
    got_first_byte_at = None
    req_c = HttpStreamRequest(connect_timeout=10, read_timeout=600, method=up_cancel.method, url=up_cancel.url, headers=up_cancel.headers, content=up_cancel.body)
    async with up_cancel.stream_context_hook(req_c, None) as resp:
        ait = resp.aiter_bytes()
        first = await ait.__anext__()
        got_first_byte_at = time.monotonic()
    cm = up_cancel.stream_context_hook(req_c, None)
    resp = await cm.__aenter__()
    ait = resp.aiter_bytes()
    await ait.__anext__()
    t_exit = time.monotonic()
    await cm.__aexit__(None, None, None)
    t_after_exit = time.monotonic()
    await asyncio.sleep(0.6)  # allow Go cancel to close socket -> peer sees FIN
    check("P1 early stream exit returns to caller promptly (<0.5s)", (t_after_exit - t_exit) < 0.5, f"{(t_after_exit-t_exit)*1000:.1f}ms")

    # ---- Test 3: HTTPS CONNECT proxy (https:// proxy endpoint) works end-to-end ----
    sent_records.clear()
    ch_px = AgyAcpCliChannel(entries["agy-https-proxy"])
    up_px = await ch_px.build_upstream_request({"model": "m", "messages": [{"role": "user", "content": "via https proxy"}]}, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    st_px, body_px = await consume_full(up_px)
    check("P1 https:// CONNECT proxy tunnel + target TLS succeeds with 200 OK", st_px == 200 and b"OK_FINE" in body_px, f"{st_px} {body_px[:200]}")

    chmod.agy_transport.open_agy_stream = real_open_ref
    print(f"\nP1 RESULT: {len(passed)} passed, {len(failed)} failed")
    if failed:
        for f in failed: print("FAILED:", f)
        sys.exit(1)

asyncio.run(main())
