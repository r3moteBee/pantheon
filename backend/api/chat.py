"""Chat API — POST /api/chat, GET /api/chat/history, WebSocket /ws/chat.

Enhanced with automatic memory extraction after conversations and
file attachment support with semantic indexing.
"""
from __future__ import annotations
import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Query, UploadFile, File
from pydantic import BaseModel

from agent import tool_results
from agent.core import AgentCore
from config import get_settings
from mcp_client.elicitation import ElicitationBroker
from mcp_client.manager import get_mcp_manager
from memory.manager import create_memory_manager
from models.provider import get_provider_for
from skills.resolver import resolve_explicit, resolve_auto, build_skill_context
from skills.registry import get_skill_registry
from skills.models import SkillDiscoveryMode

from utils.background import spawn

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter()

# Track message counts per session for interval-based extraction
_session_message_counts: dict[str, int] = {}

# Image extensions used to route attachments to the extraction pipeline
from utils.vision import IMAGE_EXTENSIONS as _IMAGE_EXTENSIONS


class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None
    project_id: str = "default"
    stream: bool = True


class ChatResponse(BaseModel):
    session_id: str
    response: str
    project_id: str
    route: dict[str, Any] | None = None


# Active WebSocket connections
_active_connections: dict[str, WebSocket] = {}

# Pending skill suggestions awaiting user accept/decline
_pending_suggestions: dict[str, dict] = {}

async def _build_agent(
    *,
    provider,
    memory_manager,
    project_id,
    session_id,
    skill_context=None,
    active_skill_name=None,
    elicit=None,
    tool_status=None,
    cancel_events=None,
    confirm=None,
):
    """Pick AgentCore() vs AgentCore.from_session() based on history.

    ``elicit`` (mcp_client.elicitation.Elicitor) is how an MCP server asks
    the user for input mid-call; ``tool_status`` / ``cancel_events`` carry an
    MCP background task's progress and the user's cancel. Only the WebSocket
    chat passes them.

    First turn: empty working_memory.
    Resume / subsequent turns: rehydrate working_memory from messages table
    so the agent sees the conversation so far.
    """
    from memory.episodic import EpisodicMemory
    from agent.tools import host_exec_allowed
    host_exec = host_exec_allowed("interactive")
    try:
        existing = await EpisodicMemory().get_history(session_id=session_id, limit=1)
    except Exception:
        existing = []
    if existing:
        return await AgentCore.from_session(
            provider=provider,
            project_id=project_id,
            session_id=session_id,
            memory_manager=memory_manager,
            skill_context=skill_context,
            active_skill_name=active_skill_name,
            host_exec=host_exec,
            interactive=True,
            channel="web",
            elicit=elicit,
            tool_status=tool_status,
            cancel_events=cancel_events,
            confirm=confirm,
        )
    return AgentCore(
        provider=provider,
        memory_manager=memory_manager,
        project_id=project_id,
        session_id=session_id,
        skill_context=skill_context,
        active_skill_name=active_skill_name,
        host_exec=host_exec,
        interactive=True,
        channel="web",
        elicit=elicit,
        tool_status=tool_status,
        cancel_events=cancel_events,
        confirm=confirm,
    )


# ── Per-turn model routing (llm_config/router.py) ─────────────────────

# Per-conversation routing settings live in the conversation's metadata
# under "routing": {mode: "auto"|"manual"|None, model: {endpoint, model}|None,
# sensitivity, urgency}. None / missing = follow the global setting.
_ROUTING_KEYS = ("mode", "model", "sensitivity", "urgency")


async def get_conversation_routing(session_id: str) -> dict[str, Any]:
    from memory.episodic import EpisodicMemory
    try:
        conv = await EpisodicMemory().get_conversation(session_id)
        meta = json.loads(conv["metadata"]) if (conv and conv.get("metadata")) else {}
    except Exception:
        logger.debug("conversation routing read failed", exc_info=True)
        meta = {}
    r = meta.get("routing") if isinstance(meta, dict) else None
    return {k: (r or {}).get(k) for k in _ROUTING_KEYS}


def validate_conversation_routing(block: dict[str, Any]) -> dict[str, Any]:
    """Raises ValueError. ``model`` (one tool-capable model for the whole
    conversation) only with mode "manual"."""
    from llm_config import context, store
    unknown = set(block) - set(_ROUTING_KEYS)
    if unknown:
        raise ValueError(f"unknown routing field(s): {', '.join(sorted(unknown))}")
    out = {k: block.get(k) for k in _ROUTING_KEYS}
    context.validate_block({k: out[k] for k in ("mode", "sensitivity", "urgency") if out[k] is not None},
                           source="conversation")
    m = out.get("model")
    if m is not None:
        if out.get("mode") != "manual":
            raise ValueError("a single model needs mode 'manual'")
        if not isinstance(m, dict) or not m.get("endpoint") or not m.get("model"):
            raise ValueError("model must be {endpoint, model}")
        if m["endpoint"] not in {e.name for e in store.list_endpoints()}:
            raise ValueError(f"unknown endpoint {m['endpoint']!r}")
        if not store.get_profile(m["endpoint"], m["model"]).tools:
            raise ValueError(f"{m['model']} isn't marked tool-capable")
        out["model"] = {"endpoint": m["endpoint"], "model": m["model"]}
    return out


async def set_conversation_routing(session_id: str, block: dict[str, Any],
                                   project_id: str | None = None) -> dict[str, Any]:
    from memory.episodic import EpisodicMemory
    clean = validate_conversation_routing(block)
    await EpisodicMemory().merge_conversation_metadata(session_id, {"routing": clean},
                                                       project_id=project_id or "default")
    return clean


def _routing_context(conv: dict[str, Any]):
    from llm_config import context
    if not any(conv.get(k) for k in ("mode", "sensitivity", "urgency")):
        return None
    return context.RoutingContext(
        mode=conv.get("mode"), mode_source="conversation" if conv.get("mode") else "global",
        sensitivity=conv.get("sensitivity"), urgency=conv.get("urgency"))


def _single_model_provider(entry: dict[str, str]):
    from llm_config.store import entries_to_resolved
    from models.provider import ModelProvider, RoutedProvider
    chain = entries_to_resolved([entry])
    if not chain:
        return None
    rr = chain[0]
    return RoutedProvider("agent", [(ModelProvider(base_url=rr.base_url, api_key=rr.api_key, model=rr.model,
                                                   embedding_model=rr.model), rr.endpoint_name)])


async def _route_turn(agent, message: str, session_id: str, skill_name: str | None,
                      conv: dict[str, Any] | None = None):
    """Pick this turn's task class and point the agent at its provider.
    Runs before agent.chat so the model never changes inside a tool loop.
    Any router failure leaves the agent on its default (agent) provider.

    The conversation's routing settings apply: one fixed model (manual),
    or auto routing with this turn's hints (token estimate, image)."""
    from llm_config import context
    from llm_config import router as chat_router
    from models.provider import BlockedProvider, get_provider_for
    conv = conv or {}
    if conv.get("mode") == "manual" and conv.get("model"):
        prov = _single_model_provider(conv["model"])
        if prov is not None:
            agent.provider = prov
            return chat_router.RouteDecision("agent", "model", "this conversation uses one model",
                                             endpoint=conv["model"]["endpoint"], model=conv["model"]["model"])
    try:
        skill = get_skill_registry().get(skill_name) if skill_name else None
        try:
            working = agent._get_working_messages()
        except Exception:
            working = []
        history_chars = sum(len(str(m.get("content") or "")) for m in working)
        decision = await chat_router.decide(
            message, session_id=session_id, history_chars=history_chars, history=working, skill=skill,
        )
    except Exception:
        logger.exception("chat router failed — using agent class")
        return None
    auto_mode = context.effective_mode(decision.task_class)[0] == "auto"
    if auto_mode:
        hints = context.hints_for(decision.task_class, est_tokens=decision.est_tokens,
                                  need_vision=chat_router.has_images(message))
        prov = get_provider_for(decision.task_class, hints)
        if prov is not None:
            agent.provider = prov
            cands = getattr(prov, "candidates", None) or []
            if cands:
                decision.endpoint, decision.model = cands[0]
            decision.resolution_id = getattr(prov, "resolution_id", None)
            if isinstance(prov, BlockedProvider):
                decision.notes.append("blocked: no model allowed for this sensitivity")
    elif decision.task_class != "agent":
        prov = get_provider_for(decision.task_class)
        if prov is not None:
            agent.provider = prov
    logger.info("chat route: %s via %s (%s) -> %s/%s", decision.task_class, decision.rule,
                decision.reason, decision.endpoint, decision.model)
    return decision


def _finish_route(decision, served: list, session_id: str, message: str,
                  outcome: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Log the decision with the model that actually answered (after any
    fallback) and the turn's outcome; return the dict sent to the UI and
    stored on the message."""
    if decision is None:
        return None
    import uuid as _uuid
    from llm_config import router as chat_router
    from llm_config.usage import record_decision
    decision_id = _uuid.uuid4().hex[:16]
    served_model = served[-1][1] if served else None
    record_decision(
        session_id=session_id, task_class=decision.task_class, rule=decision.rule,
        reason=decision.public()["reason"], endpoint=decision.endpoint, model=decision.model,
        served_model=served_model, message_chars=len(message or ""), est_tokens=decision.est_tokens,
        decision_id=decision_id, outcome=outcome,
        resolution_id=getattr(decision, "resolution_id", None),
    )
    chat_router.remember_decision(session_id, decision_id, decision.task_class)
    route = decision.public()
    route["decision_id"] = decision_id
    if served:
        route["served_endpoint"], route["served_model"] = served[-1]
    return route


async def _stream_turn(agent, message: str, session_id: str, send, *,
                       skill_name: str | None = None, stream: bool = True):
    """Route, run one agent turn and forward its events via ``send``.
    Returns (full_response, route). Keeps draining after a client
    disconnect (send drops silently) so pending tool calls finish and the
    reply is still saved. Records the turn's outcome for tuning."""
    import time as _time
    from llm_config import context as routing_context
    from llm_config import router as chat_router
    from models.provider import served_models
    try:
        chat_router.note_user_message(session_id, message)
    except Exception:
        logger.debug("correction check failed", exc_info=True)
    conv = await get_conversation_routing(session_id)
    # The conversation's mode/sensitivity/urgency hold for the whole turn,
    # including the agent's own sub-calls (summaries, extraction).
    ctx_token = routing_context.set_for_task(_routing_context(conv))
    try:
        decision = await _route_turn(agent, message, session_id, skill_name, conv)
    except BaseException:
        routing_context.reset(ctx_token)
        raise
    if decision is not None:
        await send({"type": "model_route", **decision.public()})
    served: list = []
    token = served_models.set(served)
    outcome: dict[str, Any] = {"tool_calls": 0, "tool_errors": 0, "stream_error": False}
    started = _time.monotonic()
    full_response, route, finished = "", None, False
    try:
        async for event in agent.chat(message, stream=stream):
            etype = event.get("type")
            # context_loaded is AgentCore's synthetic pre-recall event, not a
            # tool the model chose — don't count it.
            if etype == "tool_call" and event.get("name") != "context_loaded":
                outcome["tool_calls"] += 1
            elif etype == "tool_result" and event.get("name") != "context_loaded":
                # AgentCore flags it; fall back to the same check for
                # events from anything else.
                failed = event["is_error"] if "is_error" in event else tool_results.is_error(event.get("result"))
                if failed:
                    outcome["tool_errors"] += 1
            elif etype == "error":
                outcome["stream_error"] = True
            elif etype == "done":
                full_response = event.get("full_response", "")
                outcome.update(latency_ms=int((_time.monotonic() - started) * 1000),
                               iterations=event.get("iterations"),
                               truncated=bool(event.get("truncated")))
                route = _finish_route(decision, served, session_id, message, outcome)
                finished = True
                if route:
                    event = {**event, "route": route}
            await send(event)
    finally:
        served_models.reset(token)
        routing_context.reset(ctx_token)
        if not finished:
            outcome.setdefault("latency_ms", int((_time.monotonic() - started) * 1000))
            if not outcome["stream_error"] and decision is not None:
                outcome["stream_error"] = True  # turn died without a done event
            route = _finish_route(decision, served, session_id, message, outcome)
    return full_response, route


def _model_command_reply(session_id: str, message: str) -> tuple[str | None, str | None, str | None]:
    """Handle a leading "/model [class] [message]".
    Returns (reply, remaining_message, pinned_class); reply is None when the
    message isn't a /model command."""
    from llm_config import router as chat_router
    cmd = chat_router.parse_model_command(message)
    if cmd is None:
        return None, message, None
    cls, rest = cmd
    if cls is None:
        pinned = chat_router.get_override(session_id) or "auto"
        return (f"Model routing for this conversation: **{pinned}**. "
                f"Use `/model <{'|'.join(chat_router.CHAT_CLASSES)}|auto>`."), "", pinned
    try:
        chat_router.set_override(session_id, cls)
    except ValueError as e:
        return str(e), "", None
    pinned = chat_router.get_override(session_id) or "auto"
    reply = ("Routing is automatic again for this conversation." if pinned == "auto"
             else f"This conversation is pinned to **{pinned}**. `/model auto` to undo.")
    return reply, rest, pinned



@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    """Send a message to the agent and get a response (non-streaming).

    Mirrors the WebSocket path's skill-discovery flow:
      - explicit /skill-name invocations → activate that skill
      - auto-discovery when discovery_mode in ('suggest','auto') →
        fire the top match above threshold (REST has no chip UX so
        'suggest' is treated as 'auto' here)
    """
    session_id = req.session_id or str(uuid.uuid4())
    provider = get_provider_for("agent")
    memory = create_memory_manager(
        project_id=req.project_id,
        session_id=session_id,
        provider=provider,
    )

    message = req.message
    skill_context: str | None = None
    active_skill_name: str | None = None

    reply, message, _pinned = _model_command_reply(session_id, message)
    if reply is not None and not message:
        return ChatResponse(session_id=session_id, response=reply, project_id=req.project_id)

    # 0. /connection:prompt (MCP prompt chosen by the user; no elicitor here)
    from mcp_client.prompts import missing_arguments, render_prompt, resolve_prompt_command
    typed_message = None
    prompt_cmd = resolve_prompt_command(message, get_mcp_manager())
    if prompt_cmd:
        missing = missing_arguments(prompt_cmd["prompt"], prompt_cmd["arguments"])
        if missing:
            raise HTTPException(status_code=400, detail=f"prompt needs {', '.join(missing)}")
        try:
            typed_message = message
            message = await render_prompt(prompt_cmd)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"could not fetch the prompt: {e}")

    # 1. Explicit /skill-name invocation
    explicit_skill, remaining_message = resolve_explicit(message) if not prompt_cmd else (None, message)
    if explicit_skill:
        registry = get_skill_registry()
        skill = registry.get(explicit_skill)
        if skill:
            active_skill_name = explicit_skill
            skill_context = build_skill_context(skill, project_id=req.project_id)
            message = remaining_message or message
            try:
                from skills import analytics as _sa
                _sa.record_fire(explicit_skill, source="explicit")
            except Exception:
                pass
    else:
        # 2. Auto-discovery
        try:
            from utils.chat_settings import skill_discovery as _sd
            discovery_mode = _sd(req.project_id)
        except Exception:
            discovery_mode = "off"
        if discovery_mode in ("suggest", "auto"):
            try:
                matches = resolve_auto(
                    message,
                    project_id=req.project_id,
                    mode=SkillDiscoveryMode(discovery_mode),
                    top_k=1,
                )
                if matches and matches[0]["score"] >= 3.0:
                    skill = matches[0]["skill"]
                    active_skill_name = skill.name
                    skill_context = build_skill_context(skill, project_id=req.project_id)
                    try:
                        from skills import analytics as _sa
                        # In REST we cannot pause-and-confirm, so mark
                        # the source as 'auto_rest' regardless of the
                        # configured mode.
                        _sa.record_fire(skill.name, source="auto_rest")
                    except Exception:
                        pass
                    logger.info(
                        "REST chat: auto-fired skill %s (score=%s, mode=%s)",
                        skill.name, matches[0]["score"], discovery_mode,
                    )
            except Exception:
                logger.exception("REST chat: skill auto-discovery failed")

    agent = await _build_agent(
        provider=provider,
        memory_manager=memory,
        project_id=req.project_id,
        session_id=session_id,
        skill_context=skill_context,
        active_skill_name=active_skill_name,
    )

    # Persist like the WebSocket path so the next REST call (and history,
    # extraction, recall) sees this turn. Saved after _build_agent so
    # from_session doesn't replay the message agent.chat is about to add.
    try:
        await memory.episodic.save_message(
            session_id=session_id, project_id=req.project_id,
            role="user", content=typed_message or message,
        )
    except Exception as e:
        logger.warning("REST chat: failed to save user message: %s", e)

    errors: list[str] = []

    async def _collect(event: dict[str, Any]) -> None:
        if event.get("type") == "error":
            errors.append(event.get("message") or "agent error")

    full_response, route = await _stream_turn(
        agent, message, session_id, _collect, skill_name=active_skill_name, stream=False,
    )
    if errors:
        raise HTTPException(status_code=500, detail=errors[0])

    if full_response:
        try:
            await memory.episodic.save_message(
                session_id=session_id, project_id=req.project_id,
                role="assistant", content=full_response,
                metadata={"route": route} if route else None,
            )
        except Exception as e:
            logger.warning("REST chat: failed to save assistant message: %s", e)

    return ChatResponse(
        session_id=session_id,
        response=full_response,
        project_id=req.project_id,
        route=route,
    )


@router.get("/chat/history")
async def get_history(
    session_id: str = Query(...),
    project_id: str = Query(default="default"),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    """Get conversation history for a session."""
    from memory.episodic import EpisodicMemory
    episodic = EpisodicMemory()
    messages = await episodic.get_history(session_id=session_id, limit=limit)
    return {"session_id": session_id, "messages": messages, "count": len(messages)}


@router.get("/chat/sessions")
async def list_sessions(
    project_id: str = Query(default="default"),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """List recent chat sessions for a project."""
    from memory.episodic import EpisodicMemory
    episodic = EpisodicMemory()
    sessions = await episodic.get_sessions(project_id=project_id, limit=limit)
    return {"sessions": sessions, "project_id": project_id}


# Registered by main.py at /ws/chat (no /api prefix) - not on this router, which
# would also have served it at /api/ws/chat.
async def websocket_chat(websocket: WebSocket) -> None:
    """WebSocket endpoint for streaming chat with the agent."""
    from api.auth import authorize_websocket
    if not await authorize_websocket(websocket):
        return
    await websocket.accept()
    connection_id = str(uuid.uuid4())

    client_gone = False

    async def _send(event: dict[str, Any]) -> None:
        """Send to the client; after the first failure, drop silently."""
        nonlocal client_gone
        if client_gone:
            return
        try:
            await websocket.send_json(event)
        except Exception:
            client_gone = True
    _active_connections[connection_id] = websocket
    logger.info(f"WebSocket connected: {connection_id}")

    broker = ElicitationBroker(_send, timeout=float(settings.mcp_elicitation_timeout_seconds))
    turn: asyncio.Task | None = None

    async def _handle(data: dict[str, Any]) -> None:
        """One chat frame: a message, a skill accept/decline or a model pin."""

        message = data.get("message", "")
        session_id = data.get("session_id") or str(uuid.uuid4())
        project_id = data.get("project_id", "default")


        # ── Skill accept / decline from interactive suggestion ───
        if data.get("type") == "skill_accept":
            suggestion_id = data.get("suggestion_id")
            pending = _pending_suggestions.pop(suggestion_id, None)
            if not pending:
                await _send({"type": "error", "message": "Suggestion expired or not found"})
                return
            # Re-use the original message, session, and project but now with skill context
            message = pending["message"]
            session_id = pending["session_id"]
            project_id = pending["project_id"]
            skill_name = pending["skill"]
            registry = get_skill_registry()
            skill = registry.get(skill_name)
            skill_context = build_skill_context(skill, project_id=project_id) if skill else None
            active_skill_name = skill_name if skill else None
            try:
                from skills import analytics as _sa
                _sa.record_fire(skill_name, source="suggest_accepted")
            except Exception:
                pass
            await _send({"type": "session_start", "session_id": session_id})
            if skill:
                await _send({
                    "type": "skill_active",
                    "skill": skill_name,
                    "description": skill.manifest.description,
                })

            provider = get_provider_for("agent")
            memory = create_memory_manager(
                project_id=project_id, session_id=session_id, provider=provider,
            )
            # Jump straight to agent run with skill context
            agent = await _build_agent(
                elicit=broker.ask,
                tool_status=broker.tool_status,
                cancel_events=broker.cancel_events,
                confirm=broker.confirm,
                provider=provider,
                memory_manager=memory,
                project_id=project_id,
                session_id=session_id,
                                    skill_context=skill_context,
                                    active_skill_name=active_skill_name,
            )

            try:
                await memory.episodic.save_message(
                    session_id=session_id, project_id=project_id,
                    role="user", content=message,
                )
            except Exception as e:
                logger.warning("Failed to save user message to episodic: %s", e)

            full_response, route = await _stream_turn(
                agent, message, session_id, _send, skill_name=active_skill_name,
            )

            if full_response:
                try:
                    await memory.episodic.save_message(
                        session_id=session_id, project_id=project_id,
                        role="assistant", content=full_response,
                        metadata={"route": route} if route else None,
                    )
                except Exception as e:
                    logger.warning("Failed to save assistant message to episodic: %s", e)

            extraction_interval = settings.extraction_interval
            if extraction_interval > 0 and memory:
                count = _session_message_counts.get(session_id, 0) + 2
                _session_message_counts[session_id] = count
                if count >= extraction_interval:
                    _session_message_counts[session_id] = 0
                    spawn(_run_background_extraction(memory, project_id, session_id), name="extraction")
            return

        if data.get("type") == "skill_decline":
            suggestion_id = data.get("suggestion_id")
            pending = _pending_suggestions.pop(suggestion_id, None)
            if not pending:
                await _send({"type": "error", "message": "Suggestion expired or not found"})
                return
            # Run the original message WITHOUT skill context
            message = pending["message"]
            session_id = pending["session_id"]
            project_id = pending["project_id"]
            skill_context = None
            active_skill_name = None
            try:
                from skills import analytics as _sa
                _sa.record_suggestion(pending["skill"], declined=True)
            except Exception:
                pass
            await _send({"type": "session_start", "session_id": session_id})

            provider = get_provider_for("agent")
            memory = create_memory_manager(
                project_id=project_id, session_id=session_id, provider=provider,
            )
            agent = await _build_agent(
                elicit=broker.ask,
                tool_status=broker.tool_status,
                cancel_events=broker.cancel_events,
                confirm=broker.confirm,
                provider=provider,
                memory_manager=memory,
                project_id=project_id,
                session_id=session_id,
            )

            try:
                await memory.episodic.save_message(
                    session_id=session_id, project_id=project_id,
                    role="user", content=message,
                )
            except Exception as e:
                logger.warning("Failed to save user message to episodic: %s", e)

            full_response, route = await _stream_turn(
                agent, message, session_id, _send, skill_name=active_skill_name,
            )

            if full_response:
                try:
                    await memory.episodic.save_message(
                        session_id=session_id, project_id=project_id,
                        role="assistant", content=full_response,
                        metadata={"route": route} if route else None,
                    )
                except Exception as e:
                    logger.warning("Failed to save assistant message to episodic: %s", e)

            extraction_interval = settings.extraction_interval
            if extraction_interval > 0 and memory:
                count = _session_message_counts.get(session_id, 0) + 2
                _session_message_counts[session_id] = count
                if count >= extraction_interval:
                    _session_message_counts[session_id] = 0
                    spawn(_run_background_extraction(memory, project_id, session_id), name="extraction")
            return

        # Conversation routing from the composer (auto/manual, one model,
        # sensitivity, urgency).
        if isinstance(data.get("routing"), dict):
            try:
                clean = await set_conversation_routing(session_id, data["routing"], project_id)
            except ValueError as e:
                await _send({"type": "error", "message": str(e)})
                return
            await _send({"type": "conversation_routing", "session_id": session_id, "routing": clean})
            if not (data.get("message") or "").strip():
                return

        # Model pin from the chat UI's picker ("auto" clears it).
        if data.get("model_class") is not None:
            from llm_config import router as chat_router
            try:
                chat_router.set_override(session_id, data.get("model_class"))
            except ValueError as e:
                await _send({"type": "error", "message": str(e)})
                return

        # "/model <class> [message]" — pin this conversation to a class.
        reply, message, pinned = _model_command_reply(session_id, message)
        if reply is not None:
            await _send({"type": "session_start", "session_id": session_id})
            await _send({"type": "model_pin", "task_class": pinned})
            if not message:
                await _send({"type": "text_delta", "content": reply})
                await _send({"type": "done", "full_response": reply})
                return

        if not message:
            await _send({"type": "error", "message": "Empty message"})
            return

        # Send session_id back to client
        await _send({"type": "session_start", "session_id": session_id})

        provider = get_provider_for("agent")
        memory = create_memory_manager(
            project_id=project_id,
            session_id=session_id,
            provider=provider,
        )

        # ── Skill resolution ─────────────────────────────────────
        skill_context = None
        active_skill_name = None
        typed_message = None   # what the user typed, when the agent gets something else

        # 0. /connection:prompt — a prompt template the user chose from an MCP
        # server (prompts are user-controlled; the model has no tool for them).
        from mcp_client.prompts import missing_arguments, render_prompt, resolve_prompt_command
        prompt_cmd = resolve_prompt_command(message, get_mcp_manager())
        if prompt_cmd:
            missing = missing_arguments(prompt_cmd["prompt"], prompt_cmd["arguments"])
            label = f"{prompt_cmd['client'].name}:{prompt_cmd['prompt']['name']}"
            if missing:
                await _send({"type": "error", "message": f"/{label} needs {', '.join(missing)} "
                             f"(for example: /{label} {missing[0]}=...)"})
                return
            try:
                typed_message = message
                message = await render_prompt(prompt_cmd, elicit=broker.ask)
            except Exception as e:
                await _send({"type": "error", "message": f"Could not fetch prompt /{label}: {e}"})
                return
            await _send({"type": "skill_active", "skill": label,
                         "description": prompt_cmd["prompt"].get("description") or "MCP prompt"})

        # 1. Check for explicit /skill-name invocation
        explicit_skill, remaining_message = resolve_explicit(message) if not prompt_cmd else (None, message)
        if explicit_skill:
            registry = get_skill_registry()
            skill = registry.get(explicit_skill)
            if skill:
                active_skill_name = explicit_skill
                skill_context = build_skill_context(skill, project_id=project_id)
                message = remaining_message or message
                try:
                    from skills import analytics as _sa
                    _sa.record_fire(explicit_skill, source="explicit")
                except Exception:
                    pass
                await _send({
                    "type": "skill_active",
                    "skill": explicit_skill,
                    "description": skill.manifest.description,
                })
        else:
            # 2. Check for auto-discovery if enabled
            try:
                from utils.chat_settings import skill_discovery as _sd
                discovery_mode = _sd(project_id)
            except Exception:
                discovery_mode = "off"

            if discovery_mode in ("suggest", "auto"):
                matches = resolve_auto(
                    message,
                    project_id=project_id,
                    mode=SkillDiscoveryMode(discovery_mode),
                    top_k=1,
                )
                if matches and matches[0]["score"] >= 3.0:
                    best = matches[0]
                    skill = best["skill"]
                    if discovery_mode == "auto":
                        active_skill_name = skill.name
                        skill_context = build_skill_context(skill, project_id=project_id)
                        try:
                            from skills import analytics as _sa
                            _sa.record_fire(skill.name, source="auto")
                        except Exception:
                            pass
                        await _send({
                            "type": "skill_active",
                            "skill": skill.name,
                            "description": skill.manifest.description,
                            "auto": True,
                        })
                    else:
                        # suggest mode — pause and wait for accept/decline
                        suggestion_id = str(uuid.uuid4())
                        _pending_suggestions[suggestion_id] = {
                            "message": message,
                            "session_id": session_id,
                            "project_id": project_id,
                            "skill": skill.name,
                        }
                        try:
                            from skills import analytics as _sa
                            _sa.record_suggestion(skill.name)
                        except Exception:
                            pass
                        await _send({
                            "type": "skill_suggestion",
                            "skill": skill.name,
                            "description": skill.manifest.description,
                            "score": best["score"],
                            "reason": best["reason"],
                            "suggestion_id": suggestion_id,
                        })
                        # Don't run agent yet — wait for skill_accept or skill_decline
                        return

        agent = await _build_agent(
            elicit=broker.ask,
            tool_status=broker.tool_status,
            cancel_events=broker.cancel_events,
            confirm=broker.confirm,
            provider=provider,
            memory_manager=memory,
            project_id=project_id,
            session_id=session_id,
            skill_context=skill_context,
            active_skill_name=active_skill_name,
        )

        # Save user message to episodic memory
        try:
            await memory.episodic.save_message(
                session_id=session_id,
                project_id=project_id,
                role="user",
                content=typed_message or message,
            )
        except Exception as e:
            logger.warning("Failed to save user message to episodic: %s", e)

        full_response, route = await _stream_turn(
            agent, message, session_id, _send, skill_name=active_skill_name,
        )

        # Save assistant response to episodic memory
        if full_response:
            try:
                await memory.episodic.save_message(
                    session_id=session_id,
                    project_id=project_id,
                    role="assistant",
                    content=full_response,
                    metadata={"route": route} if route else None,
                )
            except Exception as e:
                logger.warning("Failed to save assistant message to episodic: %s", e)

        # Track messages and trigger extraction if interval is set
        extraction_interval = settings.extraction_interval
        if extraction_interval > 0 and memory:
            count = _session_message_counts.get(session_id, 0) + 2  # user + assistant
            _session_message_counts[session_id] = count
            if count >= extraction_interval:
                _session_message_counts[session_id] = 0
                # Fire-and-forget extraction
                spawn(_run_background_extraction(memory, project_id, session_id), name="extraction")


    async def _turn(data: dict[str, Any]) -> None:
        try:
            await _handle(data)
        except Exception as e:
            logger.error(f"WebSocket turn error: {e}", exc_info=True)
            await _send({"type": "error", "message": str(e)})

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await _send({"type": "error", "message": "Invalid JSON"})
                continue
            kind = data.get("type")

            # Handle keepalive pings from the frontend
            if kind == "ping":
                await _send({"type": "pong"})
                continue

            # The user answered an MCP server's request for input (a form or
            # a link) raised by the turn that is running.
            if kind == "elicitation_response":
                await broker.answer(data.get("elicitation_id"), data.get("responses"))
                continue

            # The user approved or denied an MCP tool that changes data.
            if kind == "tool_confirm_response":
                await broker.answer_confirm(data.get("confirm_id"), data.get("approve"))
                continue

            # The user cancelled an MCP background task a tool call is waiting on.
            if kind == "tool_cancel":
                await broker.cancel_tool(data.get("tool_id"))
                continue

            # The turn runs as a task so this loop keeps receiving while it
            # streams: pings, and elicitation answers the turn is waiting for.
            # The UI sends one message at a time; refuse a second one.
            if turn is not None and not turn.done():
                await _send({"type": "warning", "message": "A reply is still in progress."})
                continue
            turn = spawn(_turn(data), name="chat-turn")

    except WebSocketDisconnect:
        logger.info(f"WebSocket disconnected: {connection_id}")
    except Exception as e:
        logger.error(f"WebSocket error: {e}", exc_info=True)
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        client_gone = True
        broker.close()   # a turn waiting on a form gets None -> cancel
        _active_connections.pop(connection_id, None)


@router.post("/chat/attach")
async def attach_file_to_chat(
    file: UploadFile = File(...),
    project_id: str = Query(default="default"),
    session_id: str | None = Query(default=None),
) -> dict[str, Any]:
    """Upload a chat attachment into the artifact store.

    Images: stored as binary artifact under chat-attachments/YYYY-MM-DD/,
    AND an `image_extraction` job is enqueued for offline vision + OCR +
    topic extraction. The job survives chat SSE drops.

    Non-images: stored as artifact; if text-y, embedder schedules a
    semantic embed.

    Returns {artifact_id, path, content_type, size, filename, indexing,
             extraction_job_id?}.
    """
    from datetime import datetime, timezone
    from artifacts.store import get_store as get_artifact_store, is_text_type
    from artifacts import embedder
    from jobs.store import get_store as get_job_store

    filename = Path(file.filename or "attachment").name
    content = await file.read()
    content_type = file.content_type or "application/octet-stream"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    desired_path = f"chat-attachments/{today}/{filename}"
    artifact_store = get_artifact_store()
    path = artifact_store._unique_path(project_id, desired_path)
    try:
        artifact = artifact_store.create(
            project_id=project_id,
            path=path,
            content=content,
            content_type=content_type,
            title=filename,
            tags=["chat-attachment"],
            source={"kind": "chat-attach", "filename": filename},
            edited_by="user",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    result: dict[str, Any] = {
        "status": "uploaded",
        "artifact_id": artifact["id"],
        "path": artifact["path"],
        "content_type": artifact["content_type"],
        "size": artifact["size_bytes"],
        "filename": filename,
        "indexing": False,
    }

    ext = Path(filename).suffix.lower()
    if ext in _IMAGE_EXTENSIONS:
        # Enqueue background extraction — vision call decoupled from chat SSE
        payload_dict: dict[str, Any] = {"artifact_id": artifact["id"]}
        if session_id:
            payload_dict["parent_session_id"] = session_id
        try:
            job = get_job_store().create(
                job_type="image_extraction",
                project_id=project_id,
                title=f"Extract: {filename}",
                description=f"Vision + OCR + topics for {path}",
                payload=payload_dict,
                timeout_seconds=300,
            )
            result["extraction_job_id"] = job["id"]
            result["indexing"] = True
        except Exception as e:
            logger.warning(
                "image_extraction job enqueue failed for artifact %s: %s",
                artifact["id"], e,
            )
            # Artifact is durable; user can retry extraction via the Jobs panel later.
    elif is_text_type(content_type):
        embedder.schedule_embed(artifact["id"], project_id)
        result["indexing"] = True

    return result


async def _run_background_extraction(
    memory_manager: Any,
    project_id: str,
    session_id: str,
) -> None:
    """Run extraction in the background without blocking chat."""
    try:
        stats = await memory_manager.run_extraction_on_recent(message_count=20)
        total = sum(stats.values())
        if total > 0:
            logger.info(
                "Background extraction for session %s: %s",
                session_id[:8], stats,
            )
    except Exception as e:
        logger.warning("Background extraction failed: %s", e)


# ── Conversation routing (auto/manual, one model, sensitivity) ───────────

class ConversationRoutingRequest(BaseModel):
    mode: str | None = None
    model: dict[str, str] | None = None
    sensitivity: str | None = None
    urgency: str | None = None


def _routing_view(session_id: str | None, conv: dict[str, Any]) -> dict[str, Any]:
    from llm_config import context
    from llm_config.policy import get_policy
    pol = get_policy()
    return {"session_id": session_id, "routing": conv,
            "effective": {"mode": conv.get("mode") or pol.mode,
                          "sensitivity": conv.get("sensitivity") or pol.default_sensitivity,
                          "urgency": conv.get("urgency") or "normal"},
            "global_mode": pol.mode, "sensitivities": list(context.SENSITIVITIES),
            "default_sensitivity": pol.default_sensitivity,
            # Which data zones each sensitivity allows in auto mode, so the
            # control can warn when one fixed model sits outside them.
            "sensitivity_zones": {k: list(v) for k, v in pol.sensitivity_zones.items()},
            # The chat shows its routing control once auto routing has been
            # set up (or this conversation has its own setting).
            "auto_configured": bool(pol.mode == "auto" or pol.shadow or pol.pins_seeded)}


@router.get("/chat/routing")
async def get_new_chat_routing() -> dict[str, Any]:
    """The routing control's defaults for a chat that has no session yet."""
    return _routing_view(None, {k: None for k in _ROUTING_KEYS})


@router.get("/chat/sessions/{session_id}/routing")
async def get_session_routing(session_id: str) -> dict[str, Any]:
    return _routing_view(session_id, await get_conversation_routing(session_id))


@router.put("/chat/sessions/{session_id}/routing")
async def put_session_routing(session_id: str, req: ConversationRoutingRequest,
                              project_id: str | None = None) -> dict[str, Any]:
    try:
        clean = await set_conversation_routing(session_id, req.model_dump(), project_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"session_id": session_id, "routing": clean}
