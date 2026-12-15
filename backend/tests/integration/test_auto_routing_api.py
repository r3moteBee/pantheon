"""Auto routing: the settings API, conversation routing and per-task
routing blocks on jobs."""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from _auto_fixtures import fake_probe, fresh  # noqa: F401

from llm_config.models import EndpointWithKey

LOCAL = "http://10.0.0.5:11434/v1"
CLOUD = "https://openrouter.ai/api/v1"


def _endpoints():
    from llm_config import store
    store.save_endpoint(EndpointWithKey(name="homely", base_url=LOCAL, api_type="openai", api_key=""))
    store.save_endpoint(EndpointWithKey(name="router", base_url=CLOUD, api_type="openai", api_key="k"))


def _probe(monkeypatch):
    fake_probe(monkeypatch, {LOCAL: ["qwen3:32b", "llama3.2:3b"], CLOUD: ["gpt-5", "claude-x"]},
               caps={"gpt-5": {"cost_in": 1.25, "cost_out": 10.0}, "claude-x": {"cost_in": 3, "cost_out": 15}})


def run(coro):
    return asyncio.run(coro)


# ── Settings API ─────────────────────────────────────────────────

def test_registry_api_lists_refreshes_and_switches(fresh, monkeypatch):
    from api import llm_endpoints as api
    _endpoints()
    _probe(monkeypatch)
    res = run(api.refresh_registry(api.RegistryRefreshPayload()))["results"]
    assert res["homely"]["ok"] and sorted(res["router"]["added"]) == ["claude-x", "gpt-5"]
    with pytest.raises(HTTPException) as ei:
        run(api.refresh_registry(api.RegistryRefreshPayload(endpoint="nope")))
    assert ei.value.status_code == 404

    view = run(api.read_registry())
    assert {(m["endpoint"], m["model"]) for m in view["models"]} == {
        ("homely", "qwen3:32b"), ("homely", "llama3.2:3b"), ("router", "gpt-5"), ("router", "claude-x")}
    assert not any(m["opted_in"] for m in view["models"])          # opt-in by default
    eps = {e["name"]: e for e in view["endpoints"]}
    assert eps["homely"]["effective"]["locality"] == "local"
    assert eps["router"]["effective"]["data_zone"] == "public_cloud"
    assert eps["router"]["probe"]["probe_ok"]

    # one model on: its endpoint is opted in, the others stay off
    row = run(api.set_model_opt_in(api.ModelOptInPayload(endpoint="router", model="gpt-5", opted_in=True)))
    assert row["opted_in"]
    view = {(m["endpoint"], m["model"]): m for m in run(api.read_registry())["models"]}
    assert not view[("router", "claude-x")]["opted_in"]
    with pytest.raises(HTTPException):
        run(api.set_model_opt_in(api.ModelOptInPayload(endpoint="nope", model="x", opted_in=True)))

    # whole endpoint on, then everything priced above $12/M out off
    out = run(api.update_endpoint_routing("router", api.EndpointRoutingPayload(opted_in=True, jurisdiction="us")))
    assert out["opted_in"] and out["jurisdiction"] == "us"
    assert run(api.registry_bulk(api.RegistryBulkPayload(action="opt_out", max_cost_out_per_mtok=12)))["changed"] == 1
    view = {(m["endpoint"], m["model"]): m for m in run(api.read_registry())["models"]}
    assert view[("router", "gpt-5")]["opted_in"] and not view[("router", "claude-x")]["opted_in"]
    with pytest.raises(HTTPException):
        run(api.registry_bulk(api.RegistryBulkPayload(action="explode")))
    with pytest.raises(HTTPException) as ei:
        run(api.update_endpoint_routing("nope", api.EndpointRoutingPayload(locality="local")))
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei:
        run(api.update_endpoint_routing("router", api.EndpointRoutingPayload(locality="moon")))
    assert ei.value.status_code == 400


def test_policy_api_preview_and_resolutions(fresh, monkeypatch):
    from api import llm_endpoints as api
    from llm_config import registry, store
    _endpoints()
    _probe(monkeypatch)
    run(registry.refresh())
    registry.opt_in_endpoint("homely", True)
    registry.opt_in_endpoint("router", True)

    view = run(api.read_auto_policy())
    assert view["policy"]["mode"] == "manual" and "embed" in view["never_auto"]
    with pytest.raises(HTTPException):
        run(api.update_auto_policy(api.AutoPolicyPayload(update={"mode": "sometimes"})))
    with pytest.raises(HTTPException):
        run(api.update_auto_policy(api.AutoPolicyPayload(update={"classes": {"embed": {"pins_only": True}}})))
    view = run(api.update_auto_policy(api.AutoPolicyPayload(update={"mode": "auto"})))
    assert view["policy"]["mode"] == "auto" and view["policy"]["pins_seeded"]

    prev = run(api.auto_preview(task_class="agent"))
    assert prev["route"] and prev["route"][0]["endpoint"] == "homely"
    # restricted keeps to local models
    prev = run(api.auto_preview(task_class="agent", sensitivity="restricted"))
    assert {e["endpoint"] for e in prev["route"]} == {"homely"}
    for bad in ({"task_class": "embed"}, {"task_class": "nope"}, {"task_class": "agent", "sensitivity": "secret"}):
        with pytest.raises(HTTPException):
            run(api.auto_preview(**bad))

    store.resolve_route("agent")
    rows = run(api.auto_resolutions(task_class="agent"))["resolutions"]
    assert rows and rows[0]["task_class"] == "agent"
    usage = run(api.read_usage())
    assert "spend" in usage


def test_saving_an_endpoint_lists_its_models(fresh, monkeypatch):
    from api import llm_endpoints as api
    from llm_config import registry
    _probe(monkeypatch)

    async def go():
        await api.create_or_update_endpoint(EndpointWithKey(name="homely", base_url=LOCAL, api_type="openai", api_key=""))
        for _ in range(50):
            if registry.list_models("homely"):
                break
            await asyncio.sleep(0.01)
    run(go())
    assert {r.model for r in registry.list_models("homely")} == {"qwen3:32b", "llama3.2:3b"}


# ── Conversation routing ─────────────────────────────────────────

def test_conversation_routing_validation(fresh, monkeypatch):
    from api import chat
    from llm_config import store
    from llm_config.models import ModelProfile
    _endpoints()
    assert chat.validate_conversation_routing({"mode": "auto", "sensitivity": "restricted"})["sensitivity"] == "restricted"
    for bad in ({"mode": "fast"}, {"sensitivity": "secret"}, {"colour": "red"},
                {"model": {"endpoint": "router", "model": "gpt-5"}},              # needs manual
                {"mode": "manual", "model": {"endpoint": "nope", "model": "x"}},
                {"mode": "manual", "model": {"endpoint": "router"}}):
        with pytest.raises(ValueError):
            chat.validate_conversation_routing(bad)
    store.set_profiles({"router/gpt-5": ModelProfile(tools=False)})
    with pytest.raises(ValueError):
        chat.validate_conversation_routing({"mode": "manual", "model": {"endpoint": "router", "model": "gpt-5"}})
    store.set_profiles({"router/gpt-5": ModelProfile(tools=True)})
    out = chat.validate_conversation_routing({"mode": "manual", "model": {"endpoint": "router", "model": "gpt-5"}})
    assert out["model"] == {"endpoint": "router", "model": "gpt-5"}


def test_conversation_routing_is_saved_and_used(fresh, monkeypatch):
    from api import chat
    from llm_config import context, policy as pol, registry
    _endpoints()
    _probe(monkeypatch)
    run(registry.refresh())
    registry.opt_in_endpoint("homely", True)
    registry.opt_in_endpoint("router", True)
    pol.set_policy({"mode": "auto", "pins_seeded": True})
    sid = "test-" + uuid.uuid4().hex[:8]

    saved = run(chat.put_session_routing(sid, chat.ConversationRoutingRequest(sensitivity="restricted")))
    assert saved["routing"]["sensitivity"] == "restricted"
    got = run(chat.get_session_routing(sid))
    assert got["effective"] == {"mode": "auto", "sensitivity": "restricted", "urgency": "normal"}
    with pytest.raises(HTTPException):
        run(chat.put_session_routing(sid, chat.ConversationRoutingRequest(sensitivity="secret")))

    # an auto turn under that conversation's context stays on local models
    conv = run(chat.get_conversation_routing(sid))
    agent = SimpleNamespace(provider=None)

    async def turn():
        tok = context.set_for_task(chat._routing_context(conv))
        try:
            return await chat._route_turn(agent, "hello there", sid, None, conv)
        finally:
            context.reset(tok)
    decision = run(turn())
    assert decision.endpoint == "homely" and decision.resolution_id
    assert {e for e, _ in agent.provider.candidates} == {"homely"}

    # one fixed model for the conversation, whatever auto would pick
    run(chat.put_session_routing(sid, chat.ConversationRoutingRequest(
        mode="manual", model={"endpoint": "router", "model": "claude-x"})))
    conv = run(chat.get_conversation_routing(sid))
    decision = run(chat._route_turn(agent, "hello", sid, None, conv))
    assert (decision.rule, decision.model) == ("model", "claude-x")
    assert agent.provider.candidates == [("router", "claude-x")]



def test_new_chat_gets_routing_defaults_before_it_has_a_session(fresh):
    """A new chat has no session id until its first message; the composer
    still needs the defaults to show its routing control."""
    from api import chat
    from llm_config import policy as pol
    got = run(chat.get_new_chat_routing())
    assert got["session_id"] is None and got["auto_configured"] is False
    assert got["routing"] == {k: None for k in chat._ROUTING_KEYS}
    pol.set_policy({"mode": "auto", "default_sensitivity": "confidential"})
    got = run(chat.get_new_chat_routing())
    assert got["auto_configured"] is True and got["global_mode"] == "auto"
    assert got["effective"]["sensitivity"] == got["default_sensitivity"] == "confidential"
    # the zones each sensitivity allows, so the control can warn about one fixed model
    assert got["sensitivity_zones"]["restricted"] == ["local"]
    assert "public_cloud" not in got["sensitivity_zones"]["confidential"]

# ── Jobs and API tasks ───────────────────────────────────────────

def test_job_routing_block_is_validated_and_carried(fresh):
    from api import jobs
    assert jobs.routing_payload(None) == {}
    assert jobs.routing_payload({"sensitivity": "confidential", "mode": None}) == {
        "_routing": {"sensitivity": "confidential"}}
    with pytest.raises(HTTPException) as ei:
        jobs.routing_payload({"sensitivity": "secret"})
    assert ei.value.status_code == 400


def test_worker_sets_routing_context_for_the_job(fresh):
    """The job's task sees its job type and the submitted routing block."""
    from llm_config import context
    seen = {}

    async def handler():
        seen["ctx"] = context.current()
        seen["hints"] = context.hints_for("summarize")

    async def dispatch(payload, job_type):
        base = context.validate_block(payload.get("_routing"), source="api")
        tok = context.set_for_task(context.with_job(base, job_type))
        try:
            task = asyncio.create_task(handler())
        finally:
            context.reset(tok)
        assert context.current() is None          # the worker's own context is untouched
        await task

    run(dispatch({"_routing": {"sensitivity": "restricted"}}, "research"))
    assert seen["ctx"].job_type == "research" and seen["hints"].sensitivity == "restricted"
    assert seen["hints"].urgency == "background"


# ── Tuning under auto ────────────────────────────────────────────

def test_tuning_recommends_keeping_a_weak_model_off_a_class(fresh, monkeypatch):
    from llm_config import policy as pol, registry, tuning, usage
    _endpoints()
    _probe(monkeypatch)
    run(registry.refresh())
    registry.opt_in_endpoint("homely", True)
    registry.opt_in_endpoint("router", True)
    pol.set_policy({"mode": "auto", "pins_seeded": True})
    for i in range(20):
        usage.record_decision(session_id="s", task_class="agent", rule="default", reason="",
                              endpoint="homely", model="llama3.2:3b",
                              outcome={"latency_ms": 900, "stream_error": i % 2 == 0})
        usage.record_decision(session_id="s", task_class="agent", rule="default", reason="",
                              endpoint="router", model="gpt-5", outcome={"latency_ms": 900})
    for i in range(25):
        usage.record(task_class="agent", endpoint="router", model="claude-x", operation="chat",
                     attempt=0, ok=i % 3 != 0, latency_ms=500, status=None if i % 3 else "500",
                     error=None if i % 3 else "server error")
    st = tuning.stats()
    assert {(m["endpoint"], m["model"]) for m in st["models"]} == {("homely", "llama3.2:3b"), ("router", "gpt-5")}
    recs = {r["id"]: r for r in tuning.recommendations()}
    assert "auto-deny-agent-homely/llama3.2:3b" in recs
    assert "auto-off-router/claude-x" in recs
    tuning.apply_recommendation("auto-deny-agent-homely/llama3.2:3b")
    assert pol.get_policy().classes["agent"].deny == ["homely/llama3.2:3b"]
    tuning.apply_recommendation("auto-off-router/claude-x")
    assert registry.get_model("router", "claude-x").auto is False
    ids = {r["id"] for r in tuning.recommendations()}
    assert not ids & {"auto-deny-agent-homely/llama3.2:3b", "auto-off-router/claude-x"}
    # manual mode: no auto recommendations
    pol.set_policy({"mode": "manual"})
    assert not any(r["id"].startswith("auto-") for r in tuning.recommendations())
