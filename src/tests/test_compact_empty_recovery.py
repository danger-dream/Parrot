from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.responses import JSONResponse, Response

from src import compact_rescue, failover, log_db, model_metadata, scheduler


def _user(text):
    return {"role": "user", "content": text}


def _empty():
    return JSONResponse({
        "type": "message", "stop_reason": "max_tokens", "usage": {"output_tokens": 20000},
        "content": [
            {"type": "thinking", "thinking": "private reasoning"},
            {"type": "text", "text": " \n"},
            {"type": "private block name", "data": "private data"},
        ],
    })


@pytest.fixture
def rescue(monkeypatch):
    route = SimpleNamespace(candidates=[(SimpleNamespace(key="api:test"), "real")], saturated=[])
    state = SimpleNamespace(calls=[], active=0, peak=0, success=[], errors=[], route=route)
    monkeypatch.setattr(model_metadata, "get_compression_model", lambda: None)
    monkeypatch.setattr(model_metadata, "max_output_tokens", lambda *a, **kw: 12345)
    monkeypatch.setattr(model_metadata, "safe_prompt_limit", lambda *a, **kw: 1000)
    monkeypatch.setattr(compact_rescue.token_counter, "count_message_tokens", lambda msg, model: 1)
    monkeypatch.setattr(log_db, "finish_success", lambda *a, **kw: state.success.append((a, kw)))
    monkeypatch.setattr(log_db, "finish_error", lambda *a, **kw: state.errors.append((a, kw)))

    async def run(messages, responses, *, target=4, concurrency=2):
        cfg = {"compactRescue": {
            "markers": ["COMPACT"], "chunkTargetTokens": target, "segmentConcurrency": concurrency,
            "prompts": {"segment": "{segment_index}/{segment_count}: {transcript}",
                        "reduce": "{summaries} | latest={latest_summary}"},
        }}
        monkeypatch.setattr(compact_rescue.config, "get", lambda: cfg)

        async def send(schedule, body, sub_id, key, ip, stream, start, *, ingress_protocol):
            state.calls.append((sub_id, body, schedule))
            state.active += 1
            state.peak = max(state.peak, state.active)
            await asyncio.sleep(0)
            state.active -= 1
            suffix = sub_id.removeprefix("root:compact:")
            return responses.get(suffix, JSONResponse(compact_rescue.anthropic_message(f"ok-{suffix}")))

        monkeypatch.setattr(failover, "run_failover", send)
        body = {"model": "initial", "messages": [*messages, _user("COMPACT")]}
        result = await asyncio.wait_for(failover._run_compact_map_reduce_rescue(
            route, body, "root", None, "localhost", False, time.time(), time.monotonic(),
            ingress_protocol="anthropic", affinity_hit=1,
        ), timeout=3)
        state.ids = [call[0] for call in state.calls]
        state.prompts = {rid: payload["messages"][0]["content"][0]["text"]
                         for rid, payload, _ in state.calls}
        return result

    state.run = run
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2, 0])
async def test_only_empty_segment_is_split_in_order_under_existing_limit(rescue, monkeypatch, capsys, concurrency):
    route = SimpleNamespace(candidates=rescue.route.candidates, saturated=[])
    monkeypatch.setattr(failover, "_schedule_compact_compression_model_for_map_reduce",
                        lambda *a, **kw: ("compressor", route, None))
    messages = [
        _user("old COMPACT"),
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t"}]},
        _user([{"type": "tool_result", "tool_use_id": "t", "content": "private result"}]),
        _user("fourth"), _user("latest"),
    ]
    response = await rescue.run(messages, {"1": _empty()}, concurrency=concurrency)
    assert response.status_code == 200
    assert rescue.ids == [f"root:compact:{suffix}" for suffix in ("1", "2", "1.1", "1.2", "reduce")]
    assert rescue.peak == (1 if concurrency == 1 else 2)
    for sub_id, payload, schedule in rescue.calls:
        assert schedule is route and log_db._billing_root_request_id(sub_id) == "root"
        assert payload["model"] == payload["_client_visible_model"] == "compressor"
        assert payload[compact_rescue.INTERNAL_FLAG] and not payload["stream"]
        assert payload["max_tokens"] == 12345
    left, right = (rescue.prompts[f"root:compact:1.{n}"] for n in (1, 2))
    assert "old COMPACT" in left and "fourth" in right
    assert (left + right).count("--- message ") == 4
    assert all(0 < part.count("--- message ") < 4 for part in (left, right))
    assert all(('"tool_use"' in part) == ('"tool_result"' in part) for part in (left, right))
    assert rescue.prompts["root:compact:reduce"] == (
        "## Segment 1\nok-1.1\n\n## Segment 2\nok-1.2\n\n## Segment 3\nok-2 | latest=ok-2"
    )
    assert not rescue.errors and len(rescue.success) == 1
    assert rescue.success[0][0][0] == "root" and rescue.success[0][1]["retry_count"] == 4
    log = capsys.readouterr().out
    assert "stop_reason=max_tokens" in log and "thinking" in log and "output_tokens=20000" in log
    assert "private" not in log


@pytest.mark.asyncio
async def test_two_empty_segments_keep_middle_and_use_last_child_for_latest(rescue):
    middle = compact_rescue.anthropic_message("keep")
    middle["stop_reason"] = "max_tokens"  # Non-empty text still counts as success.
    response = await rescue.run([_user(str(i)) for i in range(6)], {
        "1": JSONResponse({"content": [], "stop_reason": "end_turn"}),
        "2": JSONResponse(middle), "3": _empty(),
    }, target=2)
    assert response.status_code == 200 and rescue.peak == 2
    assert rescue.ids.count("root:compact:2") == 1
    assert rescue.prompts["root:compact:3.2"].startswith("5/5:")
    assert rescue.prompts["root:compact:reduce"] == (
        "## Segment 1\nok-1.1\n\n## Segment 2\nok-1.2\n\n## Segment 3\nkeep\n\n"
        "## Segment 4\nok-3.1\n\n## Segment 5\nok-3.2 | latest=ok-3.2"
    )


def test_bisection_uses_nearest_token_boundary_not_message_count(monkeypatch):
    monkeypatch.setattr(compact_rescue.token_counter, "count_message_tokens",
                        lambda msg, model: len(msg["content"]))
    messages = [_user("large"), _user("a"), _user("b"), _user("c")]
    assert compact_rescue.bisect_compact_segment(messages) == (messages[:1], messages[1:])


@pytest.mark.asyncio
@pytest.mark.parametrize("messages", [
    [_user("private message")],
    [{"role": "assistant", "content": [{"type": "tool_use", "id": name} for name in "ab"]},
     _user([{"type": "tool_result", "tool_use_id": "b"}]),
     _user([{"type": "tool_result", "tool_use_id": "a"}])],
])
async def test_empty_indivisible_segment_fails_without_replay(rescue, messages):
    response = await rescue.run(messages, {"1": _empty()})
    assert response.status_code == 500 and rescue.ids == ["root:compact:1"]
    assert b"empty summary" in response.body and b"no safe split" in response.body
    assert b"stop_reason=max_tokens" in response.body and b"private" not in response.body
    assert not rescue.success and rescue.errors[0][0][0] == "root"


@pytest.mark.asyncio
async def test_retry_still_empty_is_terminal_even_when_splittable(rescue):
    response = await rescue.run([_user(str(i)) for i in range(8)], {"1": _empty(), "1.2": _empty()}, target=8)
    assert rescue.ids == ["root:compact:1", "root:compact:1.1", "root:compact:1.2"]
    assert response.status_code == 500 and not rescue.success
    assert b"empty summary" in response.body and b"1.2" in response.body and b"retry" in response.body
    assert b"private" not in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "reason"), [
    (JSONResponse({"type": "error", "error": {"message": "quota exceeded"}}, status_code=429), b"quota exceeded"),
    (JSONResponse({"error": {"message": "route unavailable"}}), b"route unavailable"),
    (JSONResponse({"content": []}, status_code=503), b"503"),
    (Response(b"not-json"), b"invalid compact rescue response json"),
    (JSONResponse({}), b"invalid compact rescue message content"),
])
async def test_other_segment_errors_take_priority_over_empty_sibling(rescue, error, reason):
    response = await rescue.run([_user("a"), _user("b")] * 2, {"1": _empty(), "2": error}, target=2)
    assert response.status_code == 500 and reason in response.body
    assert rescue.ids == ["root:compact:1", "root:compact:2"]


@pytest.mark.asyncio
async def test_direct_empty_falls_back_but_reduce_empty_fails_with_diagnostics(rescue, monkeypatch, capsys):
    monkeypatch.setattr(model_metadata, "get_compression_model", lambda: "compressor")
    monkeypatch.setattr(scheduler, "schedule", lambda *a, **kw: rescue.route)
    monkeypatch.setattr(model_metadata, "can_fit_for_compact", lambda *a, **kw: True)
    monkeypatch.setattr(model_metadata, "summary_reserve_tokens", lambda *a, **kw: 20000)
    monkeypatch.setattr(model_metadata, "resolve_binding", lambda *a, **kw: object())
    monkeypatch.setattr(compact_rescue.token_counter, "count_request_tokens", lambda *a, **kw: 1)
    response = await rescue.run([_user("a"), _user("b")], {"direct": _empty(), "reduce": _empty()})
    assert rescue.ids == ["root:compact:direct", "root:compact:1", "root:compact:reduce"]
    assert response.status_code == 500 and not rescue.success
    assert b"reduce produced empty summary" in response.body and b"stop_reason=max_tokens" in response.body
    log = capsys.readouterr().out
    assert any("direct compression skipped" in line and "thinking" in line for line in log.splitlines())
    assert "private" not in log and b"private" not in response.body
