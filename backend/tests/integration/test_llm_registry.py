"""Model registry: presence, opt-in rules, health, probe parsing."""
from __future__ import annotations

import pytest

from _auto_fixtures import fake_probe, fresh  # noqa: F401

from llm_config.models import EndpointWithKey

LOCAL = "http://10.0.0.5:11434/v1"
CLOUD = "https://openrouter.ai/api/v1"


def _endpoints():
    from llm_config import store
    store.save_endpoint(EndpointWithKey(name="homely", base_url=LOCAL, api_type="openai", api_key=""))
    store.save_endpoint(EndpointWithKey(name="router", base_url=CLOUD, api_type="openai", api_key="k"))


# ── Probe parsing ────────────────────────────────────────────────

def test_pricing_and_size_parsing():
    from llm_config.probe import capabilities_from_entry as caps
    c = caps({"id": "m", "pricing": {"prompt": "0.000003", "completion": "0.000015"}})
    assert (c["cost_in"], c["cost_out"]) == (3.0, 15.0)
    c = caps({"input_cost_per_token": 1e-7, "output_cost_per_token": 4e-7})
    assert (c["cost_in"], c["cost_out"]) == (0.1, 0.4)
    c = caps({"details": {"parameter_size": "32.8B", "quantization_level": "Q4_K_M"}})
    assert (c["params_b"], c["quantization"]) == (32.8, "Q4_K_M")
    assert caps({"details": {"parameter_size": "770M"}})["params_b"] == 0.77
    assert caps({"model_info": {"general.parameter_count": 8030261248}})["params_b"] == 8.03
    assert caps({"supported_parameters": ["tools", "reasoning"]})["reasoning"] is True
    # junk prices are ignored rather than guessed
    assert "cost_in" not in caps({"pricing": {"prompt": "-1", "completion": "abc"}})


@pytest.mark.asyncio
async def test_ollama_probe_reports_loaded_models_and_sizes(monkeypatch):
    from types import SimpleNamespace
    from llm_config import probe

    async def fake_get(url, *, headers, timeout=15):
        if url.endswith("/api/ps"):
            body = {"models": [{"name": "qwen3:32b"}]}
        else:
            body = {"models": [{"name": "qwen3:32b", "details": {"parameter_size": "32.8B"}},
                               {"name": "llama3.2:3b"}]}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: body)

    async def fake_post(url, *, json, headers, timeout=15):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})
    monkeypatch.setattr(probe, "_async_get", fake_get)
    monkeypatch.setattr(probe, "_async_post", fake_post)
    res = await probe.probe_models(base_url="http://localhost:11434", api_type="ollama", api_key="")
    assert res.loaded == ["qwen3:32b"]
    assert res.capabilities["qwen3:32b"]["params_b"] == 32.8


def test_guess_locality():
    from llm_config.store import guess_locality
    for url in ("http://localhost:11434", "http://127.0.0.1:8000/v1", "http://10.1.2.3/v1",
                "http://192.168.1.9:1234", "http://homely:11434", "http://gpu.lan/v1",
                "http://box.tail1234.ts.net/v1", "http://100.80.1.2/v1", "http://[::1]:8080"):
        assert guess_locality(url) == "local", url
    for url in ("https://api.openai.com/v1", "https://openrouter.ai/api/v1", "http://8.8.8.8/v1"):
        assert guess_locality(url) == "cloud", url


def test_endpoint_routing_defaults_and_edits(fresh):
    from llm_config import store
    _endpoints()
    eps = {e.name: e for e in store.list_endpoints()}
    assert store.effective_locality(eps["homely"]) == "local"
    assert store.effective_data_zone(eps["homely"]) == "local"
    assert store.effective_data_zone(eps["router"]) == "public_cloud"
    assert store.effective_admit_new(eps["homely"]) is True
    assert store.effective_admit_new(eps["router"]) is False
    assert eps["homely"].opted_in is False      # every endpoint starts opted out
    store.update_endpoint_routing("router", {"data_zone": "trusted_cloud", "jurisdiction": "US"})
    # a later save without those fields keeps them
    store.save_endpoint(EndpointWithKey(name="router", base_url=CLOUD, api_type="openai", api_key="k2"))
    ep = next(e for e in store.list_endpoints() if e.name == "router")
    assert (ep.data_zone, ep.jurisdiction) == ("trusted_cloud", "US")
    with pytest.raises(KeyError):
        store.update_endpoint_routing("nope", {"opted_in": True})
    with pytest.raises(ValueError):
        store.update_endpoint_routing("router", {"base_url": "x"})


# ── Registry ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_refresh_opt_in_and_new_models(fresh, monkeypatch):
    from llm_config import registry
    _endpoints()
    listing = {LOCAL: ["qwen3:32b", "llama3.2:3b"], CLOUD: ["openai/gpt-5", "anthropic/claude-x"]}
    fake_probe(monkeypatch, listing)
    out = await registry.refresh()
    assert out["homely"]["added"] == ["llama3.2:3b", "qwen3:32b"]
    assert all(not r.opted_in for r in registry.list_models())     # nothing used until opted in

    assert registry.opt_in_endpoint("homely", True) == 2
    assert registry.opt_in_endpoint("router", True) == 2
    assert all(r.opted_in for r in registry.list_models())

    # New models later: the local endpoint admits them, the cloud one does not.
    listing[LOCAL].append("gemma4:27b")
    listing[CLOUD].append("x-ai/grok-9")
    out = await registry.refresh()
    assert out["homely"]["added"] == ["gemma4:27b"]
    assert registry.get_model("homely", "gemma4:27b").opted_in is True
    assert registry.get_model("router", "x-ai/grok-9").opted_in is False

    # A model that disappears keeps its row (and opt-in) with present=0.
    listing[LOCAL].remove("qwen3:32b")
    out = await registry.refresh("homely")
    assert out["homely"]["gone"] == ["qwen3:32b"]
    row = registry.get_model("homely", "qwen3:32b")
    assert (row.present, row.admitted) == (False, True)
    listing[LOCAL].append("qwen3:32b")
    await registry.refresh("homely")
    assert registry.get_model("homely", "qwen3:32b").present is True

    # Endpoint opt-out is a gate over every model on it.
    registry.opt_in_endpoint("homely", False)
    assert not any(r.opted_in for r in registry.list_models("homely"))


@pytest.mark.asyncio
async def test_per_model_switch_and_bulk(fresh, monkeypatch):
    from llm_config import registry, store
    from llm_config.models import ModelProfile
    _endpoints()
    fake_probe(monkeypatch, {CLOUD: ["cheap", "pricey", "unknown-price"]})
    await registry.refresh("router")
    row = registry.set_opt_in("router", "cheap", True)
    assert row.opted_in and row.endpoint_opted_in
    # opting one model in does not admit the endpoint's others
    assert registry.get_model("router", "pricey").opted_in is False
    registry.set_opt_in("router", "cheap", None)
    assert registry.get_model("router", "cheap").opted_in is False  # follows admitted (no)

    registry.opt_in_endpoint("router", True)
    store.set_profiles({"router/cheap": ModelProfile(cost_out=0.5),
                        "router/pricey": ModelProfile(cost_out=60)})
    assert registry.bulk("opt_out", endpoint="router", max_cost_out_per_mtok=10) == 1
    on = {r.model for r in registry.list_models("router") if r.opted_in}
    assert on == {"cheap", "unknown-price"}       # unknown price is left alone
    assert registry.bulk("reset", endpoint="router") == 3
    assert len([r for r in registry.list_models("router") if r.opted_in]) == 3
    with pytest.raises(ValueError):
        registry.bulk("explode")


@pytest.mark.asyncio
async def test_failed_probe_keeps_models_and_marks_endpoint_down(fresh, monkeypatch):
    from llm_config import registry
    _endpoints()
    fake_probe(monkeypatch, {LOCAL: ["m1"]})
    await registry.refresh("homely")
    fake_probe(monkeypatch, {}, fail={LOCAL})
    out = await registry.refresh("homely")
    assert out["homely"]["ok"] is False
    assert registry.get_model("homely", "m1").present is True
    assert registry.is_down("homely")
    assert registry.probe_status()["homely"]["probe_ok"] is False


def test_delete_endpoint_forgets_its_models(fresh):
    from llm_config import registry, store
    _endpoints()
    registry.set_opt_in("homely", "m1", True)
    store.delete_endpoint("homely")
    assert registry.list_models("homely") == []


# ── Health ───────────────────────────────────────────────────────

def test_circuit_breaker(fresh, monkeypatch):
    from llm_config import registry
    _endpoints()
    v0 = registry.health_version()
    for _ in range(registry.DOWN_AFTER - 1):
        registry.record_call("homely", "m", ok=False, status="network")
    assert not registry.is_down("homely")
    registry.record_call("homely", "m", ok=False, status=503)
    assert registry.is_down("homely")
    assert registry.health_version() > v0
    # after the cooldown: half open; one more failure takes it down again
    registry._health["homely"].down_until = 0
    assert registry.health("homely")["state"] == "half_open"
    registry.record_call("homely", "m", ok=False, status=502)
    assert registry.is_down("homely")
    registry._health["homely"].down_until = 0
    registry.record_call("homely", "m", ok=True)
    assert registry.health("homely")["state"] == "up"
    # 4xx client errors don't count toward the breaker
    for _ in range(5):
        registry.record_call("homely", "m", ok=False, status=400)
    assert not registry.is_down("homely")


def test_rate_limit_and_missing_model(fresh):
    from llm_config import registry
    _endpoints()
    registry.set_opt_in("router", "m", True)
    registry.record_call("router", "m", ok=False, status=429, headers={"retry-after": "30"})
    assert registry.is_rate_limited("router", "m")
    assert not registry.is_down("router")
    registry.record_call("router", "m", ok=True, headers={"x-ratelimit-remaining-requests": "99"})
    assert not registry.is_rate_limited("router", "m")
    assert registry.health("router")["limits"]["m"]["x-ratelimit-remaining-requests"] == 99
    registry.record_call("router", "m", ok=False, status=404, error="model 'm' not found")
    row = registry.get_model("router", "m")
    assert row.present is False and "404" in row.missing_reason


def test_routed_provider_feeds_health(fresh):
    import asyncio
    import models.provider as mp
    from llm_config import registry
    _endpoints()

    class Boom(mp.ModelProvider):
        async def chat_complete(self, *a, **k):
            raise mp.LLMHTTPError(503, "busy")

    class Ok(mp.ModelProvider):
        async def chat_complete(self, *a, **k):
            return {"content": "hi", "tool_calls": [], "usage": {}}

    rp = mp.RoutedProvider("agent", [(Boom(base_url="http://x", model="a"), "homely"),
                                     (Ok(base_url="http://y", model="b"), "router")])
    for _ in range(registry.DOWN_AFTER):
        assert asyncio.run(rp.chat_complete([{"role": "user", "content": "x"}]))["content"] == "hi"
    assert registry.is_down("homely")
    assert registry.health("router")["state"] == "up"
