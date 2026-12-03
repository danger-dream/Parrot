"""Completed JSON-hop evidence survives later failure/cancellation; loopback only."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from src.tests.test_cc331_runtime_fixes import setup_runtime  # noqa: F401
from src.tests.test_antigravity_continuation_regressions import Factory, payload, req, usage
from src.tests.test_antigravity_oauth import _add_ag_account
from src.antigravity import continuation
from src.protocols.runtime import prepare_non_stream_response
from src.providers.antigravity_codec import GeminiStreamToResponses
from src.transports.http_runtime import read_non_stream_body

MODEL = "gemini-4-carbon-medium"


@pytest.mark.parametrize("ending", ["http", "wrapped_http", "drop"])
async def test_failed_json_followup_keeps_complete_hop_snapshot(ending):
    first = json.dumps(payload("prefix-A", "CONTINUATION", "NEXT", usage(10, 2))).encode()
    error = {"error": {"code": 503, "status": "UNAVAILABLE", "message": "upstream unavailable"}}
    if ending == "wrapped_http":
        error = {"response": error}
    followup = (200, [b'{"response":', httpx.ReadError("local drop")]) if ending == "drop" else (
        503, [json.dumps(error).encode()])
    factory = Factory([(200, [first]), followup])
    partial = {}
    async with continuation.guarded_continuation_context(req(), factory, lambda: None) as response:
        read = await read_non_stream_body(None, response, connect_ms=0, partial_state=partial)
    if ending == "drop":
        assert read.error is not None
        raw = partial.get("continuation_partial_body", b"")
    else:
        assert read.error is None
        raw = read.raw
    assert raw, "A complete hop must survive an incomplete later body"
    prepared = await prepare_non_stream_response(
        SimpleNamespace(provider="antigravity", type="oauth", protocol="openai-responses", key="local"),
        raw, dynamic_map=None, connect_ms=0, total_ms=0,
        translator_ctx={"antigravity_stream": GeminiStreamToResponses(model=MODEL)},
    )
    assert prepared.error is not None
    obj = json.loads(prepared.restored_text)
    assert obj["status"] == "failed"
    assert obj["output_text"] == "prefix-A"
    assert obj["usage"]["input_tokens"] == 10 and obj["usage"]["output_tokens"] == 2
    if ending != "drop":
        assert obj["error"]["code"] == "UNAVAILABLE"
        assert obj["error"]["message"] == "upstream unavailable"
    assert sorted(factory.exited) == [0, 1]


@pytest.fixture
def hops():
    state = SimpleNamespace(calls=[], ending="http", first_hops=1, waiting=threading.Event(), release=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            state.calls.append(json.loads(raw))
            number = len(state.calls)
            partial = False
            if number <= state.first_hops:
                status = 200
                data = json.dumps(payload("prefix-" + str(number), "CONTINUATION", "NEXT-" + str(number), usage(10, 2))).encode()
            elif state.ending == "http":
                status, data = 503, b'{"error":{"code":503,"status":"UNAVAILABLE"}}'
            elif state.ending == "invalid":
                status, data = 200, b'not json'
            else:
                status, data, partial = 200, b'{"response":', True
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data) + (20 if partial else 0)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
            if number > state.first_hops and state.ending == "cancel":
                state.waiting.set()
                state.release.wait(5)
            self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    state.base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        yield state
    finally:
        state.release.set()
        server.shutdown()
        server.server_close()
        worker.join(2)


@pytest.mark.parametrize("first_hops", [1, 2])
@pytest.mark.parametrize("ending", ["http", "drop", "cancel", "invalid"])
async def test_full_ingress_records_received_hops_on_failure_and_cancel(setup_runtime, monkeypatch, hops, ending, first_hops):
    import server
    from src import config, log_db, network, oauth_manager, upstream
    from src.channel import registry

    def configure(cfg):
        cfg["channels"] = []
        cfg["antigravityOAuth"]["enabled"] = True
        cfg["antigravityOAuth"]["tlsFingerprint"]["enabled"] = False
        cfg["retry"]["transient"]["enabled"] = False
        cfg["logStoreBodies"] = True
        cfg["channelSelection"] = "order"
        cfg["quotaMonitor"]["enabled"] = False
    config.update(configure)
    _add_ag_account(oauth_manager, email=f"partial-{ending}-{first_hops}@example.test", models=[MODEL], request_base_url=hops.base_url)
    registry.rebuild_from_config()

    async def token(*a, **k):
        return "fake-token"
    monkeypatch.setattr(oauth_manager, "ensure_channel_token", token)
    monkeypatch.setattr(network, "_configured_proxy_chain_or_none", lambda **k: [("local", SimpleNamespace(type="direct"))])
    hops.ending, hops.first_hops = ending, first_hops
    async with httpx.AsyncClient(trust_env=False) as physical:
        upstream.set_client(physical)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ingress:
            task = asyncio.create_task(ingress.post("/v1/responses", headers={"authorization": "Bearer audit-internal-key"},
                json={"model": MODEL, "input": "read local fixture", "store": False, "stream": False}))
            if ending == "cancel":
                async with asyncio.timeout(5):
                    while not hops.waiting.is_set():
                        await asyncio.sleep(0.005)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                hops.release.set()
            else:
                response = await task
                assert response.status_code >= 400
    conn = log_db._get_conn()
    row = conn.execute("SELECT request_id, status, http_status, input_tokens, output_tokens, usage_observed FROM request_log ORDER BY id DESC LIMIT 1").fetchone()
    attempt = conn.execute("SELECT outcome, input_tokens, output_tokens, usage_observed FROM upstream_attempt_usage ORDER BY id DESC LIMIT 1").fetchone()
    detail = conn.execute("SELECT response_body FROM request_detail WHERE request_id=?", (row["request_id"],)).fetchone()
    print("PARTIAL_CONTINUATION", ending, first_hops, dict(row), dict(attempt), detail["response_body"] if detail else None)
    assert len(hops.calls) == first_hops + 1
    assert row["status"] == ("cancelled" if ending == "cancel" else "error")
    assert attempt["outcome"] != "success"
    assert row["usage_observed"] == attempt["usage_observed"] == 1
    assert attempt["input_tokens"] == 10 * first_hops
    assert attempt["output_tokens"] == 2 * first_hops
    # Failed requests retain the existing downstream summary convention: token
    # settlement belongs to upstream_attempt_usage, not request_log counters.
    assert row["input_tokens"] == row["output_tokens"] == 0
    assert detail is not None
    for number in range(1, first_hops + 1):
        assert "prefix-" + str(number) in detail["response_body"]
    saved = json.loads(detail["response_body"])
    assert saved["status"] == "failed" and saved["error"]
    assert saved["usage"]["input_tokens"] == 10 * first_hops
    assert saved["usage"]["output_tokens"] == 2 * first_hops


async def test_partial_settlement_does_not_reuse_finished_decoder():
    from src.failover import _preserve_antigravity_partial_response
    from src.protocols.runtime import AttemptResult

    source = GeminiStreamToResponses(model=MODEL)
    source.feed(json.dumps(payload("already decoded", "STOP", usage=usage(10, 2))).encode())
    assert source.finished
    ctx = {"antigravity_stream": source}
    state = {"continuation_partial_body": json.dumps(payload("received hop", usage=usage(10, 2))).encode()}
    for _ in range(2):
        result = AttemptResult(outcome="cancelled")
        await _preserve_antigravity_partial_response(
            result, SimpleNamespace(provider="antigravity", type="oauth", protocol="openai-responses", key="local"), state, ctx,
        )
        assert result.usage_observed
        saved = json.loads(result.full_response_text)
        assert saved["output_text"] == "received hop" and saved["status"] == "failed"
        assert source.local_error_code is None
