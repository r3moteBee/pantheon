"""Auto routing: the policy engine (pure) and its seam in resolve_route."""
from __future__ import annotations

import asyncio

import pytest

from _auto_fixtures import fake_probe, fresh  # noqa: F401

from llm_config.models import AutoPolicy, EndpointWithKey, ModelProfile, RouteHints

LOCAL = "http://10.0.0.5:11434/v1"
CLOUD = "https://openrouter.ai/api/v1"
TRUSTED = "https://api.example-trusted.com/v1"


# ── Pure engine ──────────────────────────────────────────────────

def row(endpoint, model, *, locality="cloud", zone=None, opted_in=True, present=True,
        down=False, rate_limited=False, loaded=False, explicit_off=False, jurisdiction=None, **prof):
    prof.setdefault("tools", True)
    prof.setdefault("source", "known")
    return {
        "endpoint": endpoint, "model": model, "present": present, "loaded": loaded,
        "opted_in": opted_in, "auto": False if explicit_off else None, "explicit_opt_out": explicit_off,
        "locality": locality, "data_zone": zone or ("local" if locality == "local" else "public_cloud"),
        "jurisdiction": jurisdiction, "profile": ModelProfile(**prof),
        "down": down, "rate_limited": rate_limited,
    }


def policy(**kw) -> AutoPolicy:
    from llm_config.policy import _with_defaults
    return AutoPolicy.model_validate(_with_defaults(kw))


def build(cls, rows, pol=None, hints=None, stats=None):
    from llm_config import auto
    return auto.build(cls, hints or RouteHints(), rows, pol or policy(), stats or {}, {})


def route(res):
    return [(e["endpoint"], e["model"]) for e in res.route]


ROWS = [
    row("homely", "qwen3:32b", locality="local", tier="standard", context_window=32000),
    row("homely", "llama3.2:3b", locality="local", tier="fast", context_window=128000),
    row("router", "gpt-5", tier="frontier", context_window=400000, cost_in=1.25, cost_out=10),
    row("router", "claude-x", tier="frontier", context_window=200000, cost_in=3, cost_out=15),
    row("router", "gpt-5-mini", tier="fast", context_window=400000, cost_in=0.25, cost_out=2),
]


def test_same_inputs_same_route():
    a = build("agent", list(ROWS))
    b = build("agent", list(reversed(ROWS)))
    assert route(a) == route(b)
    assert len(a.route) == 3


def test_agent_prefers_frontier_and_spreads_endpoints():
    res = build("agent", ROWS)
    # agent: target frontier, standard floor -> the fast models are dropped
    assert res.excluded["below the minimum tier"] == 2
    # Balanced weighs local and cost as well as quality: the local standard
    # model outscores the cloud frontier ones...
    assert route(res)[0] == ("homely", "qwen3:32b")
    # ...and the fallback goes to the other endpoint
    assert route(res)[1][0] == "router"
    # a quality-only profile puts the frontier models first
    pol = policy(profiles={"best": {"weights": {"quality": 1}}}, classes={"agent": {"profile": "best"}})
    assert route(build("agent", ROWS, pol))[0][1] in ("gpt-5", "claude-x")


def test_extract_uses_frugal_and_prefers_local_fast():
    res = build("extract", ROWS)
    assert res.profile == "frugal"
    assert route(res)[0] == ("homely", "llama3.2:3b")


def test_filters_each_count_their_drops():
    rows = ROWS + [
        row("homely", "nomic-embed", locality="local", embedding=True, tools=False),
        row("router", "notools", tools=False),
        row("router", "unseen", opted_in=False),
        row("router", "gone", present=False),
        row("router", "mystery", source="unknown"),
        row("router", "off", explicit_off=True),
        row("router", "tiny-window", tier="frontier", context_window=8000),
    ]
    res = build("agent", rows, hints=RouteHints(est_tokens=12000))
    ex = res.excluded
    assert ex["not a chat model"] == 1
    assert ex["missing capability: tools"] == 1
    assert ex["not opted in"] == 1
    assert ex["not present"] == 1
    assert ex["unverified profile"] == 1
    assert ex["switched off"] == 1
    assert ex["context window too small"] == 1
    pol = policy(**{"global": {"allow_unverified": True}})
    assert ("router", "mystery") in [(s["endpoint"], s["model"]) for s in build("agent", rows, pol).scores]


def test_vision_hint_and_class_allow_deny_prefer():
    rows = ROWS + [row("router", "seer", tier="frontier", vision=True)]
    res = build("agent", rows, hints=RouteHints(need_vision=True))
    assert route(res) == [("router", "seer")]
    pol = policy(classes={"agent": {"deny": ["router/*"]}})
    assert {e for e, _ in route(build("agent", ROWS, pol))} == {"homely"}
    pol = policy(classes={"agent": {"allow": ["router/claude-x"]}})
    assert route(build("agent", ROWS, pol)) == [("router", "claude-x")]
    pol = policy(classes={"agent": {"prefer": ["homely/qwen3:32b"]}})
    assert route(build("agent", ROWS, pol))[0] == ("homely", "qwen3:32b")


def test_cost_ceilings_unknown_cost_passes():
    rows = ROWS + [row("router", "nocost", tier="frontier")]
    pol = policy(**{"global": {"max_cost_out_per_mtok": 12}})
    res = build("agent", rows, pol)
    assert res.excluded["over the cost ceiling"] == 1          # claude-x at 15
    assert ("router", "nocost") in [(s["endpoint"], s["model"]) for s in res.scores]


def test_sensitivity_zones_are_hard_limits():
    rows = ROWS + [row("trusted", "sovereign", tier="frontier", zone="trusted_cloud", jurisdiction="EU")]
    res = build("agent", rows, hints=RouteHints(sensitivity="restricted"))
    assert res.profile == "private"
    assert {e for e, _ in route(res)} == {"homely"}
    res = build("agent", rows, hints=RouteHints(sensitivity="confidential"))
    assert {e for e, _ in route(res)} == {"homely", "trusted"}
    # a profile with a jurisdiction list: unknown jurisdiction fails
    pol = policy(profiles={"eu": {"weights": {"quality": 1}, "jurisdictions": ["EU"]}})
    res = build("agent", rows, pol, hints=RouteHints(profile="eu"))
    assert route(res) == [("trusted", "sovereign")]
    # nothing allowed -> empty route (resolve() turns that into RouteBlocked)
    only_cloud = [r for r in ROWS if r["locality"] == "cloud"]
    assert build("agent", only_cloud, hints=RouteHints(sensitivity="restricted")).route == []


def test_pins_first_and_pins_only():
    pol = policy(classes={"code": {"pins": [{"endpoint": "homely", "model": "qwen3:32b"}]}})
    res = build("code", ROWS, pol)
    assert route(res)[0] == ("homely", "qwen3:32b")
    assert res.route[0]["reason"] == "pinned"
    assert len(res.route) == 3
    pol = policy(classes={"code": {"pins_only": True, "pins": [
        {"endpoint": "router", "model": "gpt-5"}, {"endpoint": "router", "model": "off"}]}})
    rows = ROWS + [row("router", "off", tier="frontier", explicit_off=True)]
    res = build("code", rows, pol)
    assert route(res) == [("router", "gpt-5")]
    assert res.excluded["pin skipped: switched off"] == 1
    # a pin outside the call's zone is skipped too
    res = build("code", rows, pol, hints=RouteHints(sensitivity="restricted"))
    assert res.route == []


def test_quick_and_long_context_start_pins_only():
    assert build("quick", ROWS).route == []
    assert build("long_context", ROWS).route == []
    pol = policy(classes={"long_context": {"pins_only": False}})
    res = build("long_context", ROWS, pol)
    # ranked by window size first
    assert route(res)[0][1] in ("gpt-5", "gpt-5-mini")


def test_down_and_rate_limited_are_demoted_not_dropped():
    rows = [r if r["model"] != "gpt-5" else {**r, "down": True} for r in ROWS]
    res = build("agent", rows)
    assert route(res)[-1] == ("router", "gpt-5")
    assert res.route[-1]["reason"].startswith("demoted")
    rows = [r if r["model"] != "claude-x" else {**r, "rate_limited": True} for r in ROWS]
    assert route(build("agent", rows))[-1] == ("router", "claude-x")


def test_urgent_hint_picks_urgent_profile_and_stats_matter():
    stats = {("router", "claude-x"): {"calls": 50, "errors": 0, "error_rate": 0.0, "p50_ms": 800},
             ("router", "gpt-5"): {"calls": 50, "errors": 20, "error_rate": 0.4, "p50_ms": 20000}}
    res = build("agent", ROWS, hints=RouteHints(urgency="urgent"), stats=stats)
    assert res.profile == "urgent"
    assert route(res)[0] == ("router", "claude-x")


def test_embed_and_rerank_never_auto():
    from llm_config import auto
    for cls in ("embed", "rerank"):
        with pytest.raises(ValueError):
            auto.build(cls, RouteHints(), ROWS, policy())


# ── Policy store ─────────────────────────────────────────────────

def test_policy_defaults_and_validation(fresh):
    from llm_config import policy as pol
    p = pol.get_policy()
    assert p.mode == "manual" and p.default_sensitivity == "internal"
    assert set(p.profiles) >= {"balanced", "frugal", "private", "urgent"}
    assert p.classes["quick"].pins_only and p.classes["long_context"].pins_only
    with pytest.raises(ValueError):
        pol.set_policy({"classes": {"embed": {"pins_only": True}}})
    with pytest.raises(ValueError):
        pol.set_policy({"classes": {"agent": {"profile": "nope"}}})
    v = pol.set_policy({"profiles": {"mine": {"weights": {"cost": 5}}}}).version
    assert pol.set_policy({"classes": {"agent": {"profile": "mine"}}}).version == v + 1
    assert pol.set_policy({"profiles": {"frugal": None}}).profiles["frugal"]  # defaults come back


def test_first_auto_seeds_pins_from_manual_routes(fresh):
    from llm_config import policy as pol, store
    from llm_config.models import RouteEntry
    _endpoints()
    store.set_routes({"agent": [RouteEntry(endpoint="router", model="claude-x")],
                      "quick": [RouteEntry(endpoint="homely", model="llama3.2:3b")]})
    p = pol.set_policy({"shadow": True})
    assert p.pins_seeded
    assert [x.model for x in p.classes["agent"].pins] == ["claude-x"]
    assert [x.model for x in p.classes["code"].pins] == ["claude-x"]     # inherited
    assert [x.model for x in p.classes["quick"].pins] == ["llama3.2:3b"]  # own route only
    assert p.classes["vision"].pins == []
    # not seeded again on later writes
    pol.set_policy({"classes": {"agent": {"pins": []}}})
    assert pol.set_policy({"mode": "auto"}).classes["agent"].pins == []


# ── The seam: resolve_route / get_provider_for ───────────────────

def _endpoints():
    from llm_config import store
    store.save_endpoint(EndpointWithKey(name="homely", base_url=LOCAL, api_type="openai", api_key=""))
    store.save_endpoint(EndpointWithKey(name="router", base_url=CLOUD, api_type="openai", api_key="k"))


async def _registry(monkeypatch):
    from llm_config import registry
    _endpoints()
    fake_probe(monkeypatch, {LOCAL: ["qwen3:32b", "llama3.2:3b"], CLOUD: ["gpt-5", "claude-x"]})
    await registry.refresh()


def test_manual_mode_is_unchanged(fresh, monkeypatch):
    from llm_config import policy as pol, store
    from llm_config.models import RouteEntry
    asyncio.run(_registry(monkeypatch))
    store.set_routes({"agent": [RouteEntry(endpoint="router", model="claude-x"),
                                RouteEntry(endpoint="homely", model="qwen3:32b")]})
    before = [(r.endpoint_name, r.model) for r in store.resolve_route("code")]
    pol.set_policy({"profiles": {"mine": {"weights": {"cost": 1}}}})
    assert pol.get_policy().mode == "manual"
    assert [(r.endpoint_name, r.model) for r in store.resolve_route("code")] == before
    assert store.effective_route("code") == []      # own route only, as before
    assert store.route_signature("agent")[0] == "manual"


def test_auto_mode_builds_from_opted_in_models(fresh, monkeypatch):
    from llm_config import policy as pol, registry, store, usage
    asyncio.run(_registry(monkeypatch))
    registry.opt_in_endpoint("homely", True)
    registry.opt_in_endpoint("router", True)
    pol.set_policy({"mode": "auto"})        # no manual routes -> no pins
    chain = store.resolve_route("agent")
    assert chain and chain[0].model == "qwen3:32b"
    assert {r.endpoint_name for r in chain[:2]} == {"router", "homely"}
    assert store.route_signature("agent")[0] == "auto"
    rows = usage.resolutions(task_class="agent")
    assert len(rows) == 1 and rows[0]["route"][0]["model"] == chain[0].model
    store.resolve_route("agent")            # memoized: no second log row
    assert len(usage.resolutions(task_class="agent")) == 1
    # embed stays manual even in auto mode
    assert store.route_signature("embed")[0] == "manual"


def test_auto_with_nothing_opted_in_serves_manual_route(fresh, monkeypatch):
    from llm_config import policy as pol, store
    from llm_config.models import RouteEntry
    asyncio.run(_registry(monkeypatch))
    pol.set_policy({"mode": "auto", "pins_seeded": True})
    store.set_routes({"agent": [RouteEntry(endpoint="router", model="claude-x")]})
    assert [r.model for r in store.resolve_route("agent")] == ["claude-x"]
    # quick does not inherit agent's route in auto mode either
    assert store.effective_route("quick") == []


def test_restricted_call_blocks_instead_of_going_to_cloud(fresh, monkeypatch):
    import models.provider as mp
    from llm_config import auto, context, policy as pol, registry, store
    from llm_config.models import RouteEntry
    asyncio.run(_registry(monkeypatch))
    registry.opt_in_endpoint("router", True)
    store.set_routes({"agent": [RouteEntry(endpoint="router", model="claude-x")]})
    pol.set_policy({"mode": "auto", "pins_seeded": True})
    hints = RouteHints(sensitivity="restricted")
    with pytest.raises(auto.RouteBlocked) as ei:
        store.resolve_route("agent", hints)
    assert "restricted" in str(ei.value)
    with context.use(context.RoutingContext(sensitivity="restricted")):
        prov = mp.get_provider_for("agent")
        assert isinstance(prov, mp.BlockedProvider)
        events = asyncio.run(_collect(prov.chat([{"role": "user", "content": "x"}])))
        assert events[0]["type"] == "error" and "sensitivity" in events[0]["message"]
    # a local model opted in fixes it
    registry.set_opt_in("homely", "qwen3:32b", True)
    assert [r.model for r in store.resolve_route("agent", hints)] == ["qwen3:32b"]


async def _collect(gen):
    return [e async for e in gen]


def test_conversation_can_stay_manual_while_auto_is_on(fresh, monkeypatch):
    import models.provider as mp
    from llm_config import context, policy as pol, registry, store
    from llm_config.models import RouteEntry
    asyncio.run(_registry(monkeypatch))
    registry.opt_in_endpoint("homely", True)
    store.set_routes({"agent": [RouteEntry(endpoint="router", model="claude-x")]})
    pol.set_policy({"mode": "auto", "pins_seeded": True})
    assert mp.get_provider_for("agent").model in ("qwen3:32b", "llama3.2:3b")
    with context.use(context.RoutingContext(mode="manual", mode_source="conversation")):
        assert mp.get_provider_for("agent").model == "claude-x"


def test_shadow_logs_but_manual_serves(fresh, monkeypatch):
    import models.provider as mp
    from llm_config import policy as pol, registry, store, usage
    from llm_config.models import RouteEntry
    asyncio.run(_registry(monkeypatch))
    registry.opt_in_endpoint("homely", True)
    store.set_routes({"summarize": [RouteEntry(endpoint="router", model="claude-x")]})
    pol.set_policy({"shadow": True})      # seeds pins from the manual routes once
    pol.set_policy({"classes": {"summarize": {"pins": []}}})
    assert mp.get_provider_for("summarize").model == "claude-x"
    rows = usage.resolutions(task_class="summarize", shadow=True)
    assert rows and rows[0]["route"][0]["endpoint"] == "homely"


def test_validate_routing_block():
    from llm_config import context
    assert context.validate_block(None, source="api") is None
    ctx = context.validate_block({"mode": "manual", "sensitivity": "confidential"}, source="api")
    assert (ctx.mode, ctx.mode_source, ctx.sensitivity) == ("manual", "api", "confidential")
    for bad in ({"mode": "fast"}, {"sensitivity": "secret"}, {"urgency": "now"}, {"colour": "red"}):
        with pytest.raises(ValueError):
            context.validate_block(bad, source="api")


def test_hints_precedence(fresh):
    from llm_config import context, policy as pol
    pol.set_policy({"default_sensitivity": "confidential",
                    "classes": {"extract": {"sensitivity": "public"}},
                    "job_types": {"coding_task": {"sensitivity": "restricted", "profile": "urgent"}}})
    assert context.hints_for("agent").sensitivity == "confidential"
    assert context.hints_for("extract").sensitivity == "public"
    with context.use(context.with_job(None, "coding_task")):
        h = context.hints_for("extract")
        assert (h.sensitivity, h.profile, h.urgency) == ("restricted", "urgent", "background")
        with context.use(context.with_job(context.RoutingContext(sensitivity="internal"), "coding_task")):
            assert context.hints_for("extract").sensitivity == "internal"   # the call wins
