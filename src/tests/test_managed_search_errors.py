"""Managed search must project the public ingress error, not its SSE envelope."""
import json
from unittest.mock import Mock

import httpx
import pytest
from fastapi.responses import StreamingResponse

from src import errors, failover, log_db, search_tool_policy as policy
from src.protocols.output_repetition import OUTPUT_REPETITION_CODE, RepetitionHit
from src.tests import test_output_repetition as repetition, test_protocol_fake_upstreams as fx
from src.tests.search_stream_fixtures import encode, events, text_delta
from src.tests.test_search_tool_policy import reply, request, settings  # noqa: F401
from src.tests.test_search_true_stream import collect


async def test_repetition_error_after_visible_text_reaches_terminal_and_log(monkeypatch):
    hit = RepetitionHit("identical_character", 100, 100, 100, scope=("responses", "text", 0, 0))
    details = failover._committed_stream_failure_details(
        None, "stream_upstream_error", hit.message, code=OUTPUT_REPETITION_CODE, http_status=200,
    )
    extra = {"debug": "must-not-leak"}
    terminal = errors.sse_error_line_responses(
        "server_error", hit.message, code=OUTPUT_REPETITION_CODE, sequence_number=37,
        details={**details, **extra, "root_cause": {**details["root_cause"], **extra},
                 "attempts": [{**details["attempts"][0], **extra}]},
    )
    attempt = log_db.RowLogHandle("retry_chain", 1, "search-error", log_db.LogDbRef("2026-01", ":memory:"))
    finish = Mock()
    monkeypatch.setattr(log_db, "finish_managed_search_request", finish)
    invoked, closed = [], []

    async def source():
        try:
            for event, data in events(reply("responses"), "responses"):
                yield encode(event, data)
                if text_delta(data, "responses"):
                    break
            yield terminal
            pytest.fail("read past the terminal error")
        finally:
            closed.append(True)

    async def invoke(body):
        invoked.append(body)
        response = StreamingResponse(source())
        response._parrot_search_attempt_handle = attempt
        return response

    raw, frames = await collect(policy.stream(request(), "responses", invoke, request_id=attempt.request_id))
    assert len(invoked) == 1 and closed == [True]
    assert b"response.completed" not in raw and b"[DONE]" not in raw
    assert "".join(text_delta(f, "responses") for f in frames) == "F"
    assert frames[-1]["type"] == "response.failed"
    failed = frames[-1]["response"]
    assert failed["id"] == frames[0]["response"]["id"]
    assert failed["output"][0]["content"][0]["text"] == "F"
    expected = {"type": "server_error", "code": OUTPUT_REPETITION_CODE,
                "message": hit.message, "param": None, "details": details}
    assert b"must-not-leak" not in raw
    assert failed["error"] == expected
    finish.assert_called_once()
    logged = finish.call_args.kwargs
    assert (logged["status"], logged["http_status"]) == ("error", 502)
    assert logged["error_message"] == hit.message
    assert json.loads(logged["response_body"]) == {"error": expected}


@pytest.mark.parametrize("event, payload, expected", [
    ("error", {"code": "invalid_value", "param": "input"},
     {"type": "api_error", "code": "invalid_value", "message": "invalid_value", "param": "input"}),
    ("error", {"message": "stream interrupted", "details": {"debug": "must-not-leak"}},
     {"type": "api_error", "message": "stream interrupted"}),
    ("error", {"error": {"code": "nested"}, "code": "outer"}, {"code": "nested"}),
    ("response.failed", {"response": {"error": {"code": "nested"}}, "message": "outer"}, {"code": "nested"}),
    ("response.incomplete", {"response": {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}},
     {"type": "api_error", "code": "response_incomplete", "message": "upstream response incomplete: max_output_tokens"}),
    ("response.incomplete", {"response": {"status": "incomplete"}},
     {"type": "api_error", "code": "stream_incomplete", "message": "upstream response incomplete"}),
])
async def test_terminal_uses_only_public_error_fields(event, payload, expected):
    async def source():
        yield encode(event, {"type": event, **payload, "debug": "must-not-leak", "sequence_number": 90})

    async def invoke(body):
        return StreamingResponse(source())

    raw, frames = await collect(policy.stream(request(), "responses", invoke))
    assert b"must-not-leak" not in raw
    assert frames[-1]["type"] == ("response.incomplete" if event == "response.incomplete" else "response.failed")
    assert frames[-1]["response"]["error"] == expected


async def test_managed_repetition_persists_same_cause_as_attempt():
    m = fx._import_modules()
    fx._setup(m)
    fx._install_keys(m, fx._default_key())
    base = "https://search-loop.example"
    channel = fx._make_openai_channel("search-loop", base, protocol="openai-responses",
                                      alias="test-model", real="test-model")
    fx._install_channels(m, [channel])
    stream = repetition.TrackingStream(repetition._frames("responses"))
    router = fx.MockRouter()
    router.register(base, lambda req: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}))
    response, client = await fx._call_openai_handler(m, router, "responses", {**request(hosted=True), "stream": True})
    try:
        assert response.status_code == 200
        raw, frames = await collect(response)
    finally:
        await client.aclose()
    assert len(router.requests) == 1 and stream.closed
    assert b"NEVER_READ_OR_FORWARD" not in raw and b"response.completed" not in raw
    assert frames[-1]["type"] == "response.failed"
    row = repetition._assert_logged_failure(m)
    error = frames[-1]["response"]["error"]
    assert error["code"] == OUTPUT_REPETITION_CODE
    assert error["message"] == row["error_message"]
    assert error["details"]["root_cause"]["code"] == OUTPUT_REPETITION_CODE
