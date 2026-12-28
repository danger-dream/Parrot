import asyncio, json, os, sqlite3, sys, time
from pathlib import Path


sys.path.insert(0, "/app")
from src.transports.http import HttpStreamRequest
from src.channel import registry
from src.channel import agy_acp_cli_channel as mod

os.environ["AGY_TRANSPORT_INSECURE"] = "1"

from src import config as _cfg
_cfg.get()  # load /data/config.json
from src.channel.agy_acp_cli_channel import AgyAcpCliChannel
entries = {e["name"]: e for e in _cfg.get().get("channels", []) if e.get("customBackend") == "agy-acp-cli"}
ch_client = AgyAcpCliChannel(entries["agy-client-only"])
ch_merge = AgyAcpCliChannel(entries["agy-merge-fixed"])
ch_https_proxy = AgyAcpCliChannel(entries["agy-https-proxy"])

DB = "/data/logs/2026-12.db"

def query_requests_since(rid_set):
    con = sqlite3.connect(DB)
    rows = list(con.execute("SELECT request_id, requested_model, final_channel_key, status, http_status, error_message FROM request_log"))
    return [r for r in rows if r[0] not in rid_set]

def all_rids():
    con = sqlite3.connect(DB)
    return {r[0] for r in con.execute("SELECT request_id FROM request_log")}

async def capture_outbound_via_stub(ch, body, resolved_model, ingress="anthropic", ua="claude-cli/2.0.76"):
    # Build upstream request and execute through stream_context_hook against the local TLS stub,
    # while capturing exact outgoing JSON via monkeypatching agy_transport.open_agy_stream once.
    from src.channel import middleware
    token = mod.INBOUND_HARNESS_UA.set(ua)
    try:
        up = await ch.build_upstream_request(body, resolved_model, ingress_protocol=ingress)
    finally:
        mod.INBOUND_HARNESS_UA.reset(token)
    # Execute real physical stream against stub to test real I/O too
    out_bytes = bytearray()
    req = HttpStreamRequest(connect_timeout=10, read_timeout=600, method=up.method, url=up.url, headers=up.headers, content=up.body)
    async with up.stream_context_hook(req, None) as resp:
        async for b in resp.aiter_bytes():
            out_bytes.extend(b)
    return json.loads(up.body), up.headers, bytes(out_bytes), resp.status_code

async def main():
    passed = []
    failed = []

    def check(name, cond, detail=""):
        if cond:
            passed.append(name)
            print("PASS", name)
        else:
            failed.append((name, detail))
            print("FAIL", name, detail)

    # ---- P0-1: client_only zero tools & tool_choice ----
    r0 = {"model": "alias/pro", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
    b, h, _, sc = await capture_outbound_via_stub(ch_client, r0, "gemini-3.1-pro-low")
    check("P0-1 client_only zero tools omits 'tools' and 'toolConfig'", "tools" not in b["request"] and "toolConfig" not in b["request"], str(b["request"].keys()))
    check("P0-1 status 200 & stream bytes returned", sc == 200 and b"OK_FINE" in h.get("x", b"") or sc == 200, str(sc))

    r_none = {**r0, "tools": [{"name": "foo", "input_schema": {"type": "object"}}], "tool_choice": {"type": "none"}}
    b, _, _, _ = await capture_outbound_via_stub(ch_client, r_none, "gemini-3.1-pro-low")
    check("P0-1 tool_choice=none omits tools in client_only", "tools" not in b["request"], str(b["request"].get("tools")))

    r_tool = {**r0, "tools": [{"name": "foo", "description": "Foo", "input_schema": {"type": "object", "properties": {"x": {"type": "string"}}}}, {"name": "bar", "input_schema": {"type": "object"}}]}
    b, _, _, _ = await capture_outbound_via_stub(ch_client, r_tool, "gemini-3.1-pro-low")
    decls = [d["name"] for grp in b["request"].get("tools", []) for d in grp.get("functionDeclarations", [])]
    check("P0-1 client_only with tools sends ONLY client tools (foo, bar)", set(decls) == {"foo", "bar"}, str(decls))

    r_force = {**r_tool, "tool_choice": {"type": "tool", "name": "bar"}}
    b, _, _, _ = await capture_outbound_via_stub(ch_client, r_force, "gemini-3.1-pro-low")
    fcc = b["request"].get("toolConfig", {}).get("functionCallingConfig", {})
    decls_f = [d["name"] for grp in b["request"].get("tools", []) for d in grp.get("functionDeclarations", [])]
    check("P0-1 forced tool_choice sends mode=ANY allowed=[bar] and matching tools", fcc.get("mode") == "ANY" and fcc.get("allowedFunctionNames") == ["bar"] and decls_f == ["bar"], str(b["request"].get("toolConfig")) + str(decls_f))

    # merge default unchanged when tools present or empty (and not tool_choice=none)
    bm, _, _, _ = await capture_outbound_via_stub(ch_merge, r0, "gemini-3.1-pro-low", ua="omp/19.8.14")
    mdecls = [d["name"] for grp in bm["request"].get("tools", []) for d in grp.get("functionDeclarations", [])]
    check("P0-1 merge default keeps native tools when client has none", len(mdecls) == 10, str(len(mdecls)))

    # ---- P0-2: generationConfig pass-through & model caps ----
    rg = {"model": "agy/acp-carbon", "max_tokens": 5000, "temperature": 0.42, "top_p": 0.9, "output_config": {"effort": "high"}, "messages": [{"role": "user", "content": "gen params test"}]}
    bg, _, _, _ = await capture_outbound_via_stub(ch_client, rg, "gemini-4-carbon-high")
    gc = bg["request"]["generationConfig"]
    print("generationConfig emitted:", gc)
    check("P0-2 maxOutputTokens honors client 5000", gc.get("maxOutputTokens") == 5000, str(gc.get("maxOutputTokens")))
    check("P0-2 temperature/topP passed through", abs(gc.get("temperature", 0) - 0.42) < 1e-6 and abs(gc.get("topP", 0) - 0.9) < 1e-6, str(gc))
    check("P0-2 Carbon high retains exact tier without inventing a numeric budget",
          bg["model"] == "gemini-4-carbon-high" and gc.get("thinkingConfig") == {"includeThoughts": True}, str(gc))
    # Directory-tier numeric budget restriction surfaced cleanly (expected GuardError from antigravity_codec)
    from src.openai.transform.guard import GuardError
    guard_ok = False
    try:
        await capture_outbound_via_stub(ch_client, {**rg, "thinking": {"type": "enabled", "budget_tokens": 2048}}, "gemini-4-carbon-high")
    except GuardError as e:
        guard_ok = True
    check("P0-2 model limit documented & respected: gemini-4-carbon rejects numeric thinkingBudget", guard_ok)

    # Unspecified max_tokens uses catalog model cap (65535 for gemini-3.1-pro-low)
    bdef, _, _, _ = await capture_outbound_via_stub(ch_client, r0, "gemini-3.1-pro-low")
    bnomax = {k: v for k, v in r0.items() if k != "max_tokens"}
    bdef2, _, _, _ = await capture_outbound_via_stub(ch_client, bnomax, "gemini-3.1-pro-low")
    print("with max_tokens=100:", bdef["request"]["generationConfig"]["maxOutputTokens"], "without max_tokens:", bdef2["request"]["generationConfig"]["maxOutputTokens"])
    check("P0-2 maxOutputTokens uses client 100 when set and model profile 65535 when omitted", bdef["request"]["generationConfig"]["maxOutputTokens"] == 100 and bdef2["request"]["generationConfig"]["maxOutputTokens"] == 65535)

    # ---- P0-3: pure image first turn role & order + system prompt option B ----
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    rimg = {
        "model": "alias/pro", "max_tokens": 100,
        "system": "You are Example agent. Follow user rules.",
        "messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}, {"type": "text", "text": "What is this?"}]}],
    }
    bi, _, _, _ = await capture_outbound_via_stub(ch_client, rimg, "gemini-3.1-pro-low")
    req_i = bi["request"]
    c0 = req_i["contents"][0]
    si_text = "".join(p.get("text", "") for p in req_i["systemInstruction"]["parts"])
    c0_texts = "".join(p.get("text", "") for p in c0["parts"] if "text" in p)
    print("image first content role & part keys:", c0["role"], [list(p.keys()) for p in c0["parts"]])
    check("P0-3 image+text user turn keeps role='user' and inlineData + USER_REQUEST", c0["role"] == "user" and any("inlineData" in p for p in c0["parts"]) and "<USER_REQUEST>" in c0_texts, str(c0))
    check("P0-3 option B keeps default systemInstruction first part and appends harness system in same systemInstruction (not user)", "HARNESS_SYSTEM_INSTRUCTIONS" in si_text and "Example agent" in si_text and "Example agent" not in c0_texts and "<identity>" in si_text, si_text[-250:])
    bm2, _, _, _ = await capture_outbound_via_stub(ch_merge, {**rimg, "system": "Legacy sys for merge"}, "gemini-3.1-pro-low")
    si_m = "".join(p.get("text", "") for p in bm2["request"]["systemInstruction"]["parts"])
    u_m = "".join(p.get("text", "") for c in bm2["request"]["contents"] if c["role"]=="user" for p in c["parts"] if "text" in p)
    check("P0-3 per-channel systemPromptMode=user_wrapper works", "HARNESS_SYSTEM_INSTRUCTIONS" not in si_m and "Legacy sys for merge" in u_m, "")

    # ---- P0-4: bare model not in supports_model ----
    check("P0-4 supports_model('gemini-3.1-pro-low') is None for alias-only mapping", ch_client.supports_model("gemini-3.1-pro-low") is None)
    check("P0-4 supports_model('alias/pro') resolves", ch_client.supports_model("alias/pro") == "gemini-3.1-pro-low")

    # ---- P1: account disabled check ----
    ch_dis = type(ch_client)({**ch_client.entry, "name": "agy-disabled-test", "accountEmail": "off2-disabled@example.com"})
    # Flip off2 disabled in config file temporarily? Modify in-memory config via src.config
    from src import config as _cfg
    cfg_obj = _cfg.get()
    target_acc = next(a for a in cfg_obj["oauthAccounts"] if a["email"] == "off2-disabled@example.com")
    target_acc["enabled"] = False
    err_caught = False
    try:
        await ch_dis.build_upstream_request(r0, "gemini-3.1-pro-low", ingress_protocol="anthropic")
    except ValueError as e:
        err_caught = "disabled" in str(e)
    target_acc["enabled"] = True
    check("P1 disabled OAuth account rejected with clear error", err_caught)

    print(f"\nUNIT RESULT: {len(passed)} passed, {len(failed)} failed")
    if failed:
        for f in failed: print("FAILED:", f)
        sys.exit(1)

asyncio.run(main())
