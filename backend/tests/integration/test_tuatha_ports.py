"""Fixes ported from Tuatha (2026-12-15):

- #419: tool-call arguments sent as a decoded object (abacus.ai RouteLLM)
  must not crash the streaming accumulator.
- #421: Gemini thought signatures survive streaming and go back with the
  call; unsigned steps get Google's documented dummy signature.
- #411/#418: a coding run cut off at the step limit, or one that committed
  nothing, is not reported as "ok".
"""
from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import patch

import httpx
import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))


async def _stream(chunks, base_url="https://m.test/v1", messages=None):
    from models.provider import ModelProvider
    seen = []

    def handler(req):
        seen.append(json.loads(req.content))
        sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    p = ModelProvider(base_url=base_url, api_key="k", model="m")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch("utils.http.shared_client", return_value=client):
        events = [e async for e in p.chat(messages or [{"role": "user", "content": "x"}], stream=True)]
    await client.aclose()
    return seen[0], events


# ── #419: object arguments ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stream_accepts_tool_arguments_sent_as_an_object():
    _, events = await _stream([
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "read_file", "arguments": {"path": "a.py"}}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ])
    calls = [e for e in events if e["type"] == "tool_call"]
    assert calls == [{"type": "tool_call", "id": "c1", "name": "read_file", "args": {"path": "a.py"}}]
    assert not [e for e in events if e["type"] == "error"]


def test_tool_arguments_text():
    from models.provider import tool_arguments_text
    assert tool_arguments_text('{"a": 1}') == '{"a": 1}'
    assert json.loads(tool_arguments_text({"a": 1})) == {"a": 1}
    assert tool_arguments_text(None) == "{}"


# ── #421: Gemini thought signatures ─────────────────────────────────────────

def test_is_gemini_endpoint():
    from models.provider import is_gemini_endpoint
    assert is_gemini_endpoint("https://generativelanguage.googleapis.com/v1beta/openai")
    assert is_gemini_endpoint("https://us-central1-aiplatform.googleapis.com/v1/projects/p/endpoints/openapi")
    assert not is_gemini_endpoint("https://api.openai.com/v1")
    assert not is_gemini_endpoint("https://googleapis.com.evil.test/v1")
    assert not is_gemini_endpoint(None)


def test_unsigned_steps_get_the_dummy_signature_without_changing_history():
    from models.provider import GEMINI_DUMMY_THOUGHT_SIGNATURE, with_gemini_thought_signatures
    real = {"google": {"thought_signature": "REAL"}}
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "r"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "x", "arguments": "{}"},
             "extra_content": real}]},
    ]
    before = json.dumps(history)
    out = with_gemini_thought_signatures(history)
    assert json.dumps(history) == before                       # caller's list untouched
    first = out[1]["tool_calls"]
    assert first[0]["extra_content"]["google"]["thought_signature"] == GEMINI_DUMMY_THOUGHT_SIGNATURE
    assert "extra_content" not in first[1]                     # only the first call is validated
    assert out[3]["tool_calls"][0]["extra_content"] == real    # a real signature is kept
    assert out[0] is history[0] and out[3] is history[3]       # untouched messages are shared


@pytest.mark.asyncio
async def test_gemini_request_carries_signatures_and_stream_keeps_them():
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "r"},
    ]
    sig = {"google": {"thought_signature": "SIG"}}
    body, events = await _stream([
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "extra_content": sig,
            "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ], base_url="https://generativelanguage.googleapis.com/v1beta/openai", messages=history)
    sent = body["messages"][1]["tool_calls"][0]
    assert sent["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    call = next(e for e in events if e["type"] == "tool_call")
    assert call["extra_content"] == sig and call["args"] == {"path": "a.py"}


@pytest.mark.asyncio
async def test_other_endpoints_get_no_signatures():
    history = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": "r"},
    ]
    body, _ = await _stream([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}],
                            messages=history)
    assert "extra_content" not in body["messages"][1]["tool_calls"][0]


# ── #411/#418: coding run status ────────────────────────────────────────────

def test_coding_status():
    from jobs.handlers.coding_task import coding_status
    assert coding_status(new_commits=2, truncated=False) == ("ok", "")
    status, note = coding_status(new_commits=3, truncated=True, iterations=100)
    assert status == "incomplete" and "100 steps" in note and "3 commit" in note
    status, note = coding_status(new_commits=0, truncated=False)
    assert status == "no_changes" and "without committing" in note
    # Cut off with nothing committed is still "incomplete": there is work to continue.
    assert coding_status(new_commits=0, truncated=True)[0] == "incomplete"
