"""Core agent loop with tool dispatch and streaming."""
from __future__ import annotations
import asyncio
import base64
import json
import logging
import re
import uuid
import time
from typing import Any, AsyncGenerator

from agent.follow_through import (MAX_NUDGES, announced_action, follow_through_nudge, unbacked_claim,
                                  unbacked_claim_nudge)
from agent.task_intent import IMAGE_NOTE, future_time_note, future_timing, wants_image
from agent.freshness import (followup_needs_fresh, mcp_tools_for, needs_fresh_facts, unknown_entities,
                             wants_self_description)
from agent.output_filter import ImageFilter, allowed_from, sanitize
from agent.sources import evidence_from, has_url, pick_sources
from agent.history import SESSION_RECENT_MESSAGES, budget_history, resolve_budget
from agent.prompts import build_system_prompt, render_turn_context
from agent.tools import (BOT_BLOCKED_TOOLS, HOST_EXEC_TOOLS, REPO_TOOLS, execute_tool, get_all_tool_schemas,
                         has_local_repos, is_bot_channel, repo_bound)
from agent.text_tool_calls import might_be_tool_call, recover as recover_tool_calls
from agent import context_fit, tool_results
from config import get_settings
from models.provider import ModelProvider

logger = logging.getLogger(__name__)
settings = get_settings()

MAX_TOOL_ITERATIONS = int(__import__('os').getenv('MAX_TOOL_ITERATIONS', '100'))

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}

# Max image size to inline as base64 (5 MB)
_MAX_IMAGE_SIZE = 5 * 1024 * 1024




def _build_recent_jobs_block(project_id: str | None) -> str:
    """Build the system-prompt block that lists recent background-job
    activity for the active project. Empty string when nothing recent.

    Phase H.5 — fixes the confabulation case where the agent previously
    started a long-running task, the worker died silently, and the next
    chat turn pattern-matched against chat history to claim progress.
    With this block the agent reads the actual job state from the store
    every turn.
    """
    if not project_id:
        return ""
    try:
        from datetime import timedelta
        from jobs.store import get_store
        runs = get_store().list(
            project_id=project_id,
            statuses=["queued", "running", "failed", "stalled", "completed", "cancelled"],
            started_within=timedelta(hours=24),
            include_system=False,
            limit=5,
        )
    except Exception:
        return ""
    if not runs:
        return ""

    lines = ["RECENT BACKGROUND JOB ACTIVITY (last 24h, this project):"]
    for r in runs:
        rid = (r.get("id") or "")[:8]
        rtype = r.get("job_type") or "?"
        title = (r.get("title") or "").strip() or "(untitled)"
        status = r.get("status") or "?"
        progress = r.get("progress") or ""
        error = r.get("error") or ""

        when = ""
        for col in ("completed_at", "started_at", "created_at"):
            v = r.get(col)
            if v:
                when = v[:16].replace("T", " ")
                break

        line = f"- [{rtype}] #{rid} {status.upper()} ({when}) — {title!r}"
        if status in {"failed", "stalled", "cancelled"} and error:
            line += f"\n    Error: {error[:200]}"
        elif status == "running" and progress:
            line += f"\n    Progress: {progress[:200]}"
        elif r.get("pr_url"):
            line += f"\n    PR: {r['pr_url']}"
        lines.append(line)

    lines.append(
        "\nIMPORTANT: If the user asks about a task you started earlier "
        "in this conversation, call get_job_status(job_id=...) or "
        "list_recent_jobs() to read its current state — do NOT guess at "
        "progress from chat history. Failed and stalled jobs are NOT "
        "still running; tell the user so and offer to retry."
    )
    return "\n".join(lines)




def _build_available_skills_block(project_id: str) -> str:
    """Render an 'Available skills' block listing installed skills
    with their trigger phrases. Helps the agent prefer /skill-name
    invocation over create_task or a coding task when a user
    request matches a registered trigger."""
    try:
        from skills.registry import get_skill_registry
    except Exception:
        return ""
    try:
        registry = get_skill_registry()
        skills = registry.list_for_project(project_id) or []
    except Exception:
        return ""
    if not skills:
        return ""
    lines = [
        "## Available skills (installed in this project)",
        "",
        "When a request matches a skill, run it this turn by following its steps (no create_task or coding "
        "task needed). Skills are recipes the user already approved, not scheduled tasks.",
        "",
    ]
    for sk in skills[:30]:
        try:
            name = sk.name
            desc = (sk.manifest.description or "").strip().splitlines()[0]
            desc = desc.split(". Use when")[0].split(". Use this")[0].rstrip(".")[:110]
            triggers = ", ".join(f"\"{t}\"" for t in (sk.triggers or [])[:2])
        except Exception:
            continue
        lines.append(f"- /{name}: {desc}" + (f" ({triggers})" if triggers else ""))
    if len(skills) > 30:
        lines.append(f"\n_... and {len(skills) - 30} more skills_")
    return "\n".join(lines)

def _skill_names() -> set[str]:
    try:
        from skills.registry import get_skill_registry
        return set(get_skill_registry().names())
    except Exception:
        return set()


_INSTRUCTION_RE = re.compile(
    r"\b(please|store|save|artifact|table|summary|summari[sz]e|compare|briefing|put (?:it|them|together)"
    r"|for my notes|step by step|multi-step|then)\b", re.I)


def _needs_written_query(message: str) -> bool:
    """A message whose own words make a poor search query: long, several
    sentences, or instructions about what to do with the answer."""
    m = (message or "").strip()
    sentences = len(re.findall(r"[.?!](?:\s|$)", m))
    return len(m) > 120 or sentences >= 2 or (len(m) > 60 and bool(_INSTRUCTION_RE.search(m)))


_SURVEY_RE = re.compile(
    r"\b(?:all|every|each)\s+(?:of\s+the\s+)?(?:\d+\s+)?(?:[A-Z][a-z]+\s+)?(?:states?|districts?|counties|countries|seats|races|provinces)\b"
    r"|\b\d{2,3}\s+(?:states|districts|counties|countries|seats|races|provinces)\b"
    r"|\b(?:state|district|county|country)[- ]by[- ](?:state|district|county|country)\b"
    r"|\b(?:\d+|a few|several)\s+(?:states|districts|items|countries|races)\s+at\s+a\s+time\b",
    re.I)
SURVEY_NOTE = (
    "[Pantheon note] This request covers many items - more lookups than one reply can do reliably. "
    "Do this: (1) find the list of items with one search or fetch; (2) propose "
    "create_task(job_type=\"research_batch\", name=..., description=..., plan=..., items=[...], "
    "item_question=\"... {item} ...\"); (3) tell the user what it will do and that it waits for their approval. "
    "Do not research the items one by one in this reply.\n\n"
)


SURVEY_WEB_BUDGET = 4
SURVEY_BUDGET_NOTE = (
    "[Pantheon notice] That was {n} web lookups - enough to find the list. This survey is too big for one reply. "
    "Now call create_task(job_type=\"research_batch\", name=..., description=..., plan=..., items=[the items], "
    "item_question=\"... {{item}} ...\") - no other tool - and then tell the user it waits for their approval. "
    "Do not answer the survey from memory."
)


def is_survey_request(message: str) -> bool:
    """'5 states at a time', 'state by state', 'all 50 states', 'every district'."""
    return bool(_SURVEY_RE.search(message or ""))


_SAVE_TOOLS = ("save_to_artifact", "update_artifact", "write_file")
SAVED_SHOWN_MAX = 8000
_SAVED_NOTE_RE = re.compile(r"\b(saved|stored|written|created)\b", re.I)


_CODE_FILE = re.compile(r"\.(swift|py|js|jsx|mjs|ts|tsx|java|kt|go|rs|c|cc|cpp|h|hpp|m|cs|rb|php|css|sh|sql|"
                        r"json|ya?ml|toml|xml|plist|pbxproj|gradle)$", re.I)


def _echo_saved(tool_name: str, args: dict) -> bool:
    """Whether a save is a document worth showing when the reply only says
    "saved": not the harness's task ledger (it was pasted four times into a
    reply, 2026-10-19), not workspace scratch, not source files."""
    if tool_name == "write_file":
        return False
    text = (args.get("content") or "").lstrip()
    if text.startswith("---") and "type: task-ledger" in text[:200]:
        return False
    path = args.get("path") or ""
    return "task-ledger/" not in path and not _CODE_FILE.search(path)


def _only_saved_note(text: str) -> bool:
    """A reply that only reports saving something, e.g. "Done. The briefing has been saved as `x.md`." """
    t = (text or "").strip()
    return 0 < len(t) < 300 and bool(_SAVED_NOTE_RE.search(t)) and t.count("\n") <= 3


def _with_sampling(kw: dict) -> dict:
    """Add AGENT_PRESENCE_PENALTY (when set) to a model call's extra_body."""
    p = get_settings().agent_presence_penalty
    if not p:
        return kw
    return {**kw, "extra_body": {**(kw.get("extra_body") or {}), "presence_penalty": p}}


WEB_BUDGET_NOTE = ("[Pantheon notice] That was {n} web lookups for this message - enough. Do not search again. "
                   "Write your answer now from what the results above show. For anything you could not verify, say so "
                   "and name the page where the user can find it.")
CUT_OFF_NOTE = ("\n\n*(This reply reached the length limit and was cut off here. "
                "Ask for a smaller part - one state, one section - to get the rest.)*")
# A round that ended with nothing - no text, no tool call - because the reply ran
# into the output cap (or the gateway dropped it): the model gets one nudge to go on.
EMPTY_REPLY_NOTICE = ("[Pantheon harness notice] Your last reply came back empty - it was most likely "
                      "cut off at the output limit before anything usable was written. Continue the work "
                      "in smaller pieces: split a large file into several smaller files, one per call.")
EMPTY_REPLY_NOTE = ("*(The model's reply came back empty - it most likely ran into the output limit "
                    "before writing anything. Ask for a smaller part, or send \"continue\".)*")
CUT_OFF_ARGS_ERROR = ("Error: {name} was not run - your reply hit the output limit ({cap} tokens) while "
                      "writing its arguments, so they were cut off. Make the call smaller and call it "
                      "again: split a large file into several smaller files, one call each.")
STEP_LIMIT_NOTE = ("\n\n*(Stopped after {n} steps - the limit for one message - with work still in "
                   "progress. Send \"continue\" to pick up where it left off.)*")
_VERSION_Q = re.compile(r"\b(versions?|releases?|released|out yet|update[sd]?|lts|eol)\b", re.I)


_MSG_URL = re.compile(r"https?://(?:[^\s<>\"'`()\[\]]|\([^\s()]*\))+")


def _user_urls(message: str) -> list[str]:
    """http(s) URLs the user wrote (not inside code fences), trailing punctuation stripped, de-duplicated."""
    text = re.sub(r"```.*?```", " ", message or "", flags=re.S)
    out = []
    for u in _MSG_URL.findall(text):
        u = u.rstrip(".,;:!?*_]>'\"")
        while u.endswith(")") and u.count("(") < u.count(")"):
            u = u[:-1]
        if u not in out:
            out.append(u)
    return out


def _has_web_call(calls: list[dict]) -> bool:
    """A round that looked something up: the built-in web tools, or any MCP
    tool (an outside service answers from live data - a weather server, a
    quotes feed), which the freshness guard accepts instead of a web search."""
    return any(c.get("name") in ("web_search", "web_fetch") or str(c.get("name") or "").startswith("mcp_")
               for c in calls)


def _auto_search_call(user_message: str) -> dict:
    """A web_search for the user's own words (not the model's guess - it searched
    for "Joe Biden president 2026" when it believed that was the answer)."""
    return {"type": "tool_call", "id": f"auto-search-{uuid.uuid4().hex[:8]}", "name": "web_search",
            "args": {"query": user_message.strip()[:300]}}


class AgentCore:
    """The main agent loop."""

    def __init__(
        self,
        provider: ModelProvider,
        project_id: str = "default",
        project_name: str | None = None,
        session_id: str | None = None,
        memory_manager: Any = None,
        skill_context: str | None = None,
        active_skill_name: str | None = None,
        host_exec: bool = False,
        interactive: bool = False,
        only_tools: set[str] | None = None,
        web_budget: int | None = None,
        channel: str | None = None,
        origin_channel: str | None = None,
        elicit: Any = None,
        tool_status: Any = None,
        cancel_events: dict[str, asyncio.Event] | None = None,
        confirm: Any = None,
        local_code: bool = False,
    ):
        self.provider = provider
        self.last_run: dict[str, Any] = {}   # run_autonomous: iterations, truncated
        # A coding task on a local repo (integrations/local_repos): the git_*
        # tools are offered even though no GitHub repo is bound.
        self.local_code = local_code
        # How an MCP server asks the user for input mid-call
        # (mcp_client.elicitation.Elicitor). Only a person at the web UI can
        # answer a form, so it is dropped for bots and background turns.
        web_person = interactive and not is_bot_channel(channel)
        self.elicit = elicit if web_person else None
        # Progress of an MCP background task (tasks extension) for the UI:
        # async (tool_id, tool_name, status) -> None. `cancel_events` is
        # shared with the chat layer: an Event per running tool_id that the
        # user's cancel sets (mcp_client.tasks).
        self.tool_status = tool_status if web_person else None
        self.cancel_events = cancel_events if (web_person and cancel_events is not None) else None
        # Approval for MCP tools that change data (mcp_client.elicitation.Confirmer).
        self.confirm = confirm if web_person else None
        # Where replies are shown: "web" (chat UI) or a messaging adapter's
        # name; None for background jobs. Picks the user's reply style
        # (Settings → About you, utils/user_profile).
        self.channel = channel
        # Whose limits the tools run under. A background job a messaging-app
        # user started (/task) is not shown in that app, so it has no `channel`,
        # but it may do no more than a chat turn there could (BOT_BLOCKED_TOOLS).
        self.tool_channel = channel or origin_channel
        # The only tools this agent may use (None = all): the others are neither
        # offered nor run.
        # research_batch gives each per-item turn only web_search/web_fetch.
        self.only_tools = only_tools
        # Web lookups per turn before it must answer (None = AGENT_WEB_BUDGET in chat, unlimited elsewhere).
        self.web_budget = web_budget
        # True only for turns a person drives from the web UI.
        self.interactive = interactive
        # Host-exec tools (shell/code/git) are opt-in per construction site.
        # Default False so any new caller is safe by default. Messaging-app
        # turns never get them, even with AGENT_HOST_EXEC=always.
        self.host_exec = host_exec and not is_bot_channel(self.tool_channel)
        self.project_id = project_id
        self.project_name = project_name
        self.session_id = session_id or str(uuid.uuid4())
        self.memory_manager = memory_manager
        self.skill_context = skill_context
        self.active_skill_name = active_skill_name
        self.working_memory: list[dict[str, str]] = []
        # Absolute position of working_memory[0] in the session (non-zero when
        # from_session loaded only the newest messages); keeps agent.history's
        # drop blocks aligned as the loaded window slides.
        self.working_offset = 0

    @classmethod
    async def from_session(
        cls,
        *,
        session_id: str,
        project_id: str = "default",
        provider,
        memory_manager=None,
        skill_context: str | None = None,
        active_skill_name: str | None = None,
        message_limit: int = 200,
        host_exec: bool = False,
        interactive: bool = False,
        channel: str | None = None,
        elicit: Any = None,
        tool_status: Any = None,
        cancel_events: dict[str, asyncio.Event] | None = None,
        confirm: Any = None,
    ) -> "AgentCore":
        """Build an AgentCore instance with working_memory pre-populated
        from the messages table for the given session_id. Used when
        the user resumes an old chat: instead of starting fresh, we
        replay the literal message history into the agent's context.

        Tool-call results from prior turns are NOT replayed as separate
        protocol messages — they're folded into the assistant message
        that triggered them. Most LLM providers accept a clean
        [user, assistant, ...] history without tool roles on resume.
        """
        from memory.episodic import EpisodicMemory
        self = cls(
            provider=provider,
            project_id=project_id,
            session_id=session_id,
            memory_manager=memory_manager,
            skill_context=skill_context,
            active_skill_name=active_skill_name,
            host_exec=host_exec,
            interactive=interactive,
            channel=channel,
            elicit=elicit,
            tool_status=tool_status,
            cancel_events=cancel_events,
            confirm=confirm,
        )
        ep = EpisodicMemory()
        history = await ep.get_history(session_id=session_id, limit=message_limit)
        try:
            self.working_offset = max(0, await ep.count_messages(session_id) - len(history))
        except Exception:
            self.working_offset = 0
        for m in history:
            role = m.get("role")
            content = (m.get("content") or "").strip()
            if not content:
                continue
            if role in ("user", "assistant", "system"):
                self.working_memory.append({"role": role, "content": content})
        return self

    def _add_working_message(self, role: str, content: Any) -> None:
        """Add message to working memory."""
        self.working_memory.append({"role": role, "content": content})

    def _build_user_content(self, message: str) -> str | list[dict]:
        """Build multimodal content blocks if the message references images.

        Two supported reference forms:
          1. New (artifact-backed):
             "[image: <path> (artifact:<artifact_id>)]"
             — bytes loaded from ArtifactStore._load_blob
          2. Legacy (workspace-backed, pre-2026.05.19):
             "uploads/<filename>.png"
             — bytes loaded from workspace/uploads/

        Returns the original string when no images are found, otherwise a
        list of content blocks (text + image_url).
        """
        image_blocks: list[dict] = []

        # ── Form 1: artifact references ────────────────────────────────
        artifact_pattern = re.compile(
            r"\[image:[^\]]*?\(artifact:([a-zA-Z0-9_\-]+)\)\]",
            re.IGNORECASE,
        )
        seen_artifacts: set[str] = set()
        artifact_store = None
        for match in artifact_pattern.finditer(message):
            artifact_id = match.group(1)
            if artifact_id in seen_artifacts:
                continue
            seen_artifacts.add(artifact_id)
            try:
                if artifact_store is None:
                    from artifacts.store import get_store as _gs
                    artifact_store = _gs()
                a = artifact_store.get(artifact_id)
                if not a or not a.get("blob_path"):
                    logger.debug("Artifact %s not found or has no blob", artifact_id)
                    continue
                ct = (a.get("content_type") or "").lower()
                # Vision models accept these MIME types; SVG and exotic types are skipped.
                if ct not in {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"}:
                    logger.debug("Artifact %s content_type %r not vision-compatible", artifact_id, ct)
                    continue
                if (a.get("size_bytes") or 0) > _MAX_IMAGE_SIZE:
                    logger.debug("Artifact %s exceeds inline size (%d bytes)",
                                 artifact_id, a.get("size_bytes") or 0)
                    continue
                raw = artifact_store._load_blob(a["blob_path"])
                b64 = base64.b64encode(raw).decode("utf-8")
                image_blocks.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{a['content_type']};base64,{b64}"},
                })
                logger.info("Inlined artifact image %s (%d KB)", artifact_id, len(raw) // 1024)
            except Exception as e:
                logger.warning("Failed to inline artifact %s: %s", artifact_id, e)

        # ── Form 2: legacy workspace uploads ──────────────────────────
        workspace_pattern = re.compile(
            r"uploads/(.+?\.(?:png|jpe?g|gif|webp|bmp))",
            re.IGNORECASE,
        )
        if self.project_id and self.project_id != "default":
            base = settings.projects_dir / self.project_id / "workspace"
        else:
            base = settings.workspace_dir
        seen_files: set[str] = set()
        for match in workspace_pattern.finditer(message):
            filename = match.group(1)
            if filename in seen_files:
                continue
            seen_files.add(filename)
            candidate = base / "uploads" / filename
            # The name comes from message text: "uploads/../../x.png" must
            # not read images from elsewhere on the host.
            from utils.paths import is_within
            if not is_within(candidate, base / "uploads"):
                logger.debug("Skipping upload path outside uploads/: %s", filename)
                continue
            if candidate.exists() and candidate.stat().st_size <= _MAX_IMAGE_SIZE:
                try:
                    raw = candidate.read_bytes()
                    b64 = base64.b64encode(raw).decode("utf-8")
                    ext = candidate.suffix.lower().lstrip(".")
                    mime = f"image/{ext}" if ext != "jpg" else "image/jpeg"
                    image_blocks.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    })
                    logger.info("Inlined workspace image %s (%d KB)", candidate.name, len(raw) // 1024)
                except Exception as e:
                    logger.warning("Failed to inline workspace image %s: %s", filename, e)

        if not image_blocks:
            return message

        return [{"type": "text", "text": message}, *image_blocks]

    def _in_context_texts(self, user_message: str, history: list[dict] | None = None) -> set[str]:
        """Texts the model will already see this turn (the history actually
        sent and the new message; chat saves the message to episodic before
        the agent runs, so recall would otherwise return the question itself).
        Turns dropped by the history budget are NOT in this set, so recall
        can bring them back."""
        texts = {user_message.strip()}
        for m in (self.working_memory if history is None else history):
            if isinstance(m.get("content"), str):
                texts.add(m["content"].strip())
        return texts

    async def _standalone_query(self, message: str, prior: list[dict]) -> str:
        """A web query written by the model for a message whose own words make a
        poor one: a follow-up ("and AMD?"), or a long instruction ("Please do a
        multi-step breakdown ... store results in an artifact ...", whose words
        found dictionary pages for "Please"). Fallback: the previous question +
        the follow-up, or the message's first sentence."""
        last_user = next((str(m.get("content") or "") for m in reversed(prior) if m.get("role") == "user"), "")
        first = re.split(r"(?<=[.?!])\s+", message.strip(), maxsplit=1)[0][:150]
        fallback = f"{last_user.rstrip('?. ')} - {message}" if last_user else first
        lines = [f"{m.get('role')}: {str(m.get('content') or '')[:300]}" for m in prior[-4:]]
        convo = ("Conversation so far:\n" + "\n".join(lines) + "\n\n") if lines else ""
        prompt = (convo + f"Latest user message: {message}\n\nToday's date: {time.strftime('%B %d, %Y')}.\n"
                  "Write ONE web search query (at most 12 words) that finds the facts the latest message needs. "
                  "If you put a year in it, use the one the user means relative to today's date. "
                  "It must stand alone: spell out what 'that', 'similar', 'the same' or 'and X?' refer to. Leave out "
                  "instructions about saving, formatting, artifacts or steps - search for the subject itself. "
                  "Reply with the query only.")
        extra = {"chat_template_kwargs": {"enable_thinking": False}} if get_settings().agent_thinking else None
        try:
            r = await asyncio.wait_for(self.provider.chat_complete(
                [{"role": "user", "content": prompt}], extra_body=extra), timeout=10)
            q = (r.get("content") or "").strip().splitlines()[0].strip(' "\'`*') if (r.get("content") or "").strip() else ""
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.info("standalone query rewrite failed: %s", e)
            q = ""
        if not q or len(q) > 200:
            q = fallback
        logger.info("Searching with a written query: %r", q)
        return q

    async def _propose_research_batch(self, user_message: str, web_evidence: dict[str, str]) -> str:
        """File the research_batch proposal a survey turn talked about but didn't make:
        the model names the items (from what the turn found) and the per-item question
        as JSON, and create_task proposes it - the user still approves it in the Tasks
        tab. Returns the note added to the reply, or "" when nothing was filed."""
        found = "\n\n".join(f"{u}\n{t[:1500]}" for u, t in list(web_evidence.items())[:6])[:8000]
        prompt = (f"User request: {user_message}\n\nWhat a few web lookups found:\n{found or '(nothing)'}\n\n"
                  "This request will be researched one item at a time. Reply with JSON only: "
                  '{"name": "<short task name>", "items": ["<item>", ...], "item_question": "<question with {item}>"}. '
                  "items = the things to research one by one (for example the states with a race), taken from the "
                  "request and the lookups above; item_question = what to find out for each item.")
        extra = {"chat_template_kwargs": {"enable_thinking": False}} if get_settings().agent_thinking else None
        try:
            r = await asyncio.wait_for(self.provider.chat_complete([{"role": "user", "content": prompt}],
                                                                   extra_body=extra), timeout=60)
            m = re.search(r"\{.*\}", r.get("content") or "", re.S)
            spec = json.loads(m.group(0)) if m else {}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.info("research_batch proposal skipped: %s", e)
            return ""
        items = [str(i).strip() for i in (spec.get("items") or []) if str(i).strip()]
        question = str(spec.get("item_question") or "").strip()
        if len(items) < 2 or not question:
            return ""
        name = str(spec.get("name") or "Research")[:80]
        result = await execute_tool(
            tool_name="create_task",
            tool_args={"name": name, "description": user_message[:500], "job_type": "research_batch",
                       "items": items, "item_question": question,
                       "plan": "1. Research each item separately and save a sourced note per item.\n"
                               "2. Write the summary from the notes."},
            memory_manager=self.memory_manager, project_id=self.project_id, session_id=self.session_id,
            last_assistant_text="", interactive=self.interactive, host_exec=self.host_exec,
            channel=self.tool_channel)
        if not str(result).startswith("Task PROPOSED"):
            logger.info("research_batch proposal not filed: %s", str(result)[:200])
            return ""
        logger.info("Filed a research_batch proposal for a survey turn: %d items", len(items))
        return (f"\n\n**Research task proposed:** *{name}* - {len(items)} items, researched one at a time with a "
                f"sourced note each, then a summary. It waits for your approval in the Tasks tab.")

    def _get_working_messages(self) -> list[dict[str, str]]:
        """Get working memory messages."""
        return self.working_memory.copy()

    async def chat(
        self,
        user_message: str,
        stream: bool = True,
        max_iterations: int | None = None,
        reanchor_text: str | None = None,
        reanchor_every: int = 15,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """``_chat_events`` with remote images in the reply shown as text, not loaded
        (agent/output_filter.py): filtered while streaming and in full_response."""
        filt = ImageFilter(allowed_from(user_message))
        async for ev in self._chat_events(user_message, stream=stream, max_iterations=max_iterations,
                                          reanchor_text=reanchor_text, reanchor_every=reanchor_every):
            t = ev.get("type")
            if t == "text_delta":
                safe = filt.feed(ev.get("content") or "")
                if safe:
                    yield {**ev, "content": safe}
                continue
            if t in ("done", "error"):
                rest = filt.flush()
                if rest:
                    yield {"type": "text_delta", "content": rest}
                if t == "done":
                    raw = ev.get("full_response") or ""
                    clean = sanitize(raw, filt.allowed)
                    if clean != raw:
                        logger.info("Reply contained external image(s) - shown as text")
                        for m in reversed(self.working_memory):
                            if m.get("role") == "assistant" and m.get("content") == raw:
                                m["content"] = clean
                                break
                    ev = {**ev, "full_response": clean}
            yield ev

    async def _chat_events(
        self,
        user_message: str,
        stream: bool = True,
        max_iterations: int | None = None,
        reanchor_text: str | None = None,
        reanchor_every: int = 15,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Process a user message and yield streaming events.

        Event types:
          {"type": "text_delta", "content": "..."}
          {"type": "tool_call", "name": "...", "args": {...}}
          {"type": "tool_result", "name": "...", "result": "..."}
          {"type": "done", "full_response": "..."}
          {"type": "error", "message": "..."}
        """
        try:
            # Conversation behaviour: the project's overrides, else the
            # global values (utils.chat_settings — the one read path).
            try:
                from utils.chat_settings import effective as _chat_settings
                _cs = _chat_settings(self.project_id or "default")
            except Exception:
                logger.warning("chat settings unavailable — using defaults", exc_info=True)
                _cs = {"tone_weight": "balanced", "context_focus": "balanced", "memory_recall": True}
            _personality_weight = _cs["tone_weight"]
            _context_focus = _cs["context_focus"]

            # History actually sent this turn: newest messages within the
            # token budget, oldest dropped in whole blocks (agent/history.py).
            history, history_dropped = budget_history(
                self._get_working_messages(), self.working_offset,
                resolve_budget(self.provider, get_settings().history_token_budget),
            )
            if history_dropped:
                logger.info("History: sending %d of %d messages (%d older ones left to recall)",
                            len(history), len(history) + history_dropped, history_dropped)

            # Pre-recall relevant memories to inject into system prompt context
            recalled_memories = None
            try:
                if _cs["memory_recall"] and self.memory_manager:
                    mgr = self.memory_manager
                    # Rerank has its own shorter budget inside recall
                    # (memory.manager.rerank_timeout) so a slow reranker
                    # cannot run this out and cost the turn every memory.
                    recall_budget = get_settings().pre_recall_timeout_seconds
                    try:
                        results = await asyncio.wait_for(
                            mgr.recall(
                                query=user_message,
                                tiers=["semantic", "episodic", "graph"],
                                project_id=self.project_id or "default",
                                limit_per_tier=5,
                                context_focus=_context_focus,
                                in_context=self._in_context_texts(user_message, history),
                                min_relevance=get_settings().recall_min_relevance,
                                session_fallback=(self.session_id if len(history) > SESSION_RECENT_MESSAGES
                                                  or history_dropped + self.working_offset else None),
                                session_min_similarity=get_settings().recall_session_min_similarity,
                                session_exclude=self._in_context_texts(user_message, history[-SESSION_RECENT_MESSAGES:]),
                            ),
                            timeout=recall_budget,
                        )
                    except asyncio.TimeoutError:
                        results = None
                        logger.warning(
                            "Pre-recall exceeded %.1fs, answering without memory context "
                            "(PRE_RECALL_TIMEOUT_SECONDS)", recall_budget,
                        )
                    if results and wants_self_description(user_message):
                        # Pantheon's own state comes from get_self_documentation; an earlier
                        # reply of ours about it may be wrong and was being repeated
                        # (2026-10-02: a generic "Microsoft Agent Framework" answer).
                        results = [r for r in results
                                   if not (r.get("tier") == "episodic" and str(r.get("content", "")).startswith("[assistant]"))]
                    if results:
                        recalled_memories = results
                        logger.debug("Pre-recalled %d memories for context", len(results))
                        summary_lines = [f"[{r.get('tier','?')}] {r.get('content','')[:120]}" for r in results]
                        yield {
                            "type": "tool_call",
                            "name": "context_loaded",
                            "args": {"sources": len(results), "tiers": list({r.get("tier") for r in results})},
                        }
                        yield {
                            "type": "tool_result",
                            "name": "context_loaded",
                            "result": "\n\n".join(summary_lines),
                        }
                else:
                    logger.debug("Memory pre-recall disabled or no memory_manager available")
            except Exception as e:
                logger.warning("Failed to pre-recall memories: %s", e)

            # Build system prompt (inject skill instructions if a skill is active)
            system_prompt = build_system_prompt(
                project_id=self.project_id,
                project_name=self.project_name,
                extra_context=self.skill_context,
                personality_weight=_personality_weight,
                host_exec=self.host_exec,
                channel=self.channel,
            )

            # Connected MCP servers' own usage notes (stable; keep before the
            # jobs block for the prompt cache).
            try:
                from mcp_client.manager import get_mcp_manager
                system_prompt += get_mcp_manager().instructions_block()
            except Exception:
                logger.debug("MCP instructions block unavailable", exc_info=True)

            # Phase H.5 — append a "recent background jobs" block so the
            # agent doesn't confabulate progress against dead tasks.
            # (appended after the skills block below: it changes with job
            # state, the skills list almost never — keep the stable part first)
            try:
                jobs_block = _build_recent_jobs_block(self.project_id)
            except Exception as e:
                jobs_block = ""
                logger.debug("recent-jobs block injection failed: %s", e)

            # H7p — append an "Available skills" block so the agent
            # knows what callable skills are installed even when
            # auto-discovery is off. When the user's message matches
            # a trigger, the agent should invoke that skill rather
            # than fall back to create_task / start_coding_task.
            try:
                skills_block = _build_available_skills_block(self.project_id)
                if skills_block:
                    system_prompt = system_prompt + "\n\n" + skills_block
            except Exception as e:
                logger.debug("available-skills block injection failed: %s", e)
            if jobs_block:
                system_prompt = system_prompt + "\n\n" + jobs_block


            # Add current user message — inline images for vision models
            user_content = self._build_user_content(user_message)
            # Per-turn context (time + recalled memory) rides in front of the
            # new message, after the history — see prompts.render_turn_context.
            turn_context = render_turn_context(
                recalled_memories, omitted_messages=history_dropped + self.working_offset)
            # A survey of many items can't be researched in one reply: the guide's
            # research_batch rule alone was never followed (0 of 18 runs), so the
            # turn gets an explicit note (agent/tools/tasks.py: research_batch).
            if self.interactive and is_survey_request(user_message):
                turn_context = turn_context + SURVEY_NOTE
            # "In 15 minutes, check ...", "remind me tomorrow at 9": the later part goes
            # to create_task, which the model never reached for unprompted (task_intent.py).
            later = future_timing(user_message) if self.interactive else None
            if later:
                turn_context = turn_context + future_time_note(later)
            # Asked for an infographic, the 9B wrote matplotlib code into the chat (2026-10-08).
            if self.interactive and wants_image(user_message):
                turn_context = turn_context + IMAGE_NOTE
            # The reply style is in the system prompt too; this repeats it next
            # to the question, where a small model actually follows it.
            if self.channel:
                try:
                    from utils.user_profile import reply_style_note
                    turn_context = turn_context + reply_style_note(self.channel)
                except Exception:
                    logger.debug("reply style note unavailable", exc_info=True)
            if isinstance(user_content, list):
                user_content = [{"type": "text", "text": turn_context}] + user_content
            else:
                user_content = turn_context + user_content
            messages = [{"role": "system", "content": system_prompt}]
            messages.extend(history)
            messages.append({"role": "user", "content": user_content})

            # Store plain text version in working memory (not base64 blobs)
            self._add_working_message("user", user_message)

            full_response = ""
            web_evidence: dict[str, str] = {}   # url -> text from this turn's web tools (agent/sources.py)
            saved_contents: list[str] = []      # what save_to_artifact / update_artifact / write_file wrote this turn
            task_created = False
            # The user's recent messages for tool checks (ToolContext.user_message): create_task
            # usually runs on the turn that approves the plan, whose own text is just "yes".
            recent_user_text = "\n".join(
                str(m.get("content") or "") for m in self.working_memory[-6:] if m.get("role") == "user"
            )[-2000:] if self.interactive else ""
            proposed_tasks: list[str] = []      # create_task proposals waiting for approval this turn
            nudges = 0                          # follow-through rounds this turn (agent/follow_through.py)
            nudged_text = ""                    # replies before a follow-through round, kept in full_response
            called_tools: set[str] = set()      # tools actually run this turn (for unbacked_claim)
            iterations = 0
            iteration_limit = max_iterations or MAX_TOOL_ITERATIONS

            # Resolve all available tools (built-in + MCP)
            all_tools = get_all_tool_schemas()
            if not self.host_exec:
                all_tools = [
                    t for t in all_tools
                    if t.get("function", {}).get("name") not in HOST_EXEC_TOOLS
                ]
            if is_bot_channel(self.tool_channel):
                all_tools = [t for t in all_tools
                             if t.get("function", {}).get("name") not in BOT_BLOCKED_TOOLS]
            if not repo_bound(self.project_id):
                # Local repos (repos/local/<name>/) use the git_* tools too; `github` needs GitHub.
                hidden = ({"github"} if (self.local_code or has_local_repos(self.project_id))
                          else REPO_TOOLS)
                all_tools = [t for t in all_tools if t.get("function", {}).get("name") not in hidden]
            if self.only_tools is not None:
                all_tools = [t for t in all_tools if t.get("function", {}).get("name") in self.only_tools]

            tool_names = {t.get("function", {}).get("name") for t in all_tools}

            # Opt-in reasoning for the agent-class model (settings.agent_thinking).
            # Only the agent class: a code/quick route may be a model where
            # thinking is slow or meaningless.
            agent_extra = None
            if get_settings().agent_thinking and getattr(self.provider, "task_class", "agent") == "agent":
                agent_extra = {"chat_template_kwargs": {"enable_thinking": True}}
            # Only sent when set, so the call is unchanged for every other provider.
            extra_kw = {"extra_body": agent_extra} if agent_extra else {}
            # Time-sensitive question (agent/freshness.py): the first round must
            # look something up on the web, or the answer comes from stale
            # training data. tool_choice="required" is NOT enforced by llama.cpp
            # with Qwen templates (measured: the model wrote prose until
            # max_tokens), so the guard is ours: round 1 is held back, and if it
            # made no web_search/web_fetch call its text is dropped and a
            # web_search for the user's own words is added.
            fresh_question = get_settings().agent_force_search and "web_search" in tool_names and (
                needs_fresh_facts(user_message))
            # ...or a name the model may not know (a product announced after training)
            entities = []
            if get_settings().agent_force_search and "web_search" in tool_names and not fresh_question:
                entities = unknown_entities(user_message, tool_names | _skill_names())
                fresh_question = bool(entities)
            auto_query = f"What is {entities[0]}?" if entities else user_message
            # ...or a follow-up in a conversation about current facts ("and Docker Engine?",
            # "can you do a similar breakdown for the house?"): searched as a standalone query
            if get_settings().agent_force_search and "web_search" in tool_names and not fresh_question \
                    and not _user_urls(user_message) \
                    and followup_needs_fresh(user_message, self.working_memory[:-1]):
                fresh_question = True
                auto_query = await self._standalone_query(user_message, self.working_memory[:-1])
            # ...and a long, instruction-style request gets a written query too
            elif fresh_question and not entities and _needs_written_query(user_message):
                auto_query = await self._standalone_query(user_message, self.working_memory[:-1])

            results_seen = False
            # Search first (AGENT_PRE_SEARCH): for a question the guard above would
            # force a lookup on anyway, run the search before round 1 instead of
            # letting round 1 decide - saves a whole model round (~1.5 s with
            # thinking), and round 1 streams its answer instead of being held.
            pre_searched = False
            # "Describe your configuration / this harness / your tools": read Pantheon's
            # real state before round 1 instead of answering from memory or the web.
            if "get_self_documentation" in tool_names and wants_self_description(user_message):
                sd = {"type": "tool_call", "id": f"auto-selfdoc-{uuid.uuid4().hex[:8]}",
                      "name": "get_self_documentation", "args": {}}
                logger.info("Self-description question - reading get_self_documentation first")
                yield sd
                result = await execute_tool(
                    tool_name="get_self_documentation", tool_args={}, memory_manager=self.memory_manager,
                    project_id=self.project_id, session_id=self.session_id, last_assistant_text="",
                    interactive=self.interactive, host_exec=self.host_exec, channel=self.tool_channel,
                )
                yield {"type": "tool_result", "name": "get_self_documentation", "result": result,
                       "tool_id": sd["id"], "is_error": tool_results.is_error(result)}
                messages.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": sd["id"], "type": "function", "function": {"name": "get_self_documentation", "arguments": "{}"}}]})
                messages.append({"role": "tool", "tool_call_id": sd["id"],
                                 "content": tool_results.for_model("get_self_documentation", result)})
            # "Write a post / email / letter ...": read the user's writing voice before
            # round 1 (utils/user_profile.drafting_voice_args) - left to the model it
            # was read 2 times in 3, and the third draft was generic prose.
            try:
                from utils.user_profile import drafting_voice_args
                voice_args = drafting_voice_args(user_message) if "writing_voice" in tool_names else None
            except Exception:
                logger.debug("writing voice pre-read unavailable", exc_info=True)
                voice_args = None
            if voice_args:
                wv = {"type": "tool_call", "id": f"auto-voice-{uuid.uuid4().hex[:8]}",
                      "name": "writing_voice", "args": voice_args}
                logger.info("Writing request - reading the user's writing voice first: %s", voice_args)
                yield wv
                result = await execute_tool(
                    tool_name="writing_voice", tool_args=voice_args, memory_manager=self.memory_manager,
                    project_id=self.project_id, session_id=self.session_id, last_assistant_text="",
                    interactive=self.interactive, host_exec=self.host_exec, channel=self.tool_channel,
                )
                yield {"type": "tool_result", "name": "writing_voice", "result": result,
                       "tool_id": wv["id"], "is_error": tool_results.is_error(result)}
                messages.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": wv["id"], "type": "function",
                    "function": {"name": "writing_voice", "arguments": json.dumps(voice_args)}}]})
                messages.append({"role": "tool", "tool_call_id": wv["id"],
                                 "content": tool_results.for_model("writing_voice", result)})
            # A URL in the user's message is read before round 1 (AGENT_PREFETCH_URLS):
            # asked "<url> - what's this about?" the agent searched memory and artifacts
            # instead of opening it (0/3), and once summarized a page from its own
            # knowledge. Read-only; the SSRF guard in web_fetch still applies.
            urls = _user_urls(user_message) if ("web_fetch" in tool_names and get_settings().agent_prefetch_urls) else []
            for u in urls[:3]:
                pf = {"type": "tool_call", "id": f"auto-fetch-{uuid.uuid4().hex[:8]}", "name": "web_fetch", "args": {"url": u}}
                logger.info("Pre-fetching the URL in the user's message: %s", u)
                yield pf
                result = await execute_tool(
                    tool_name="web_fetch", tool_args=pf["args"], memory_manager=self.memory_manager,
                    project_id=self.project_id, session_id=self.session_id, last_assistant_text="",
                    interactive=self.interactive, host_exec=self.host_exec, channel=self.tool_channel,
                )
                web_evidence.update(evidence_from("web_fetch", pf["args"], result))
                yield {"type": "tool_result", "name": "web_fetch", "result": result, "tool_id": pf["id"],
                       "is_error": tool_results.is_error(result)}
                # Say what this step is: with an empty assistant turn the model read the
                # fetch as the start of a task to finish ("Done. I've fetched and saved
                # ...") and called save_to_artifact / remember unasked.
                messages.append({"role": "assistant", "content": "(Opening the link from your message so I can "
                                 "answer from the page itself - nothing else has been done.)", "tool_calls": [{
                    "id": pf["id"], "type": "function", "function": {"name": "web_fetch", "arguments": json.dumps(pf["args"])}}]})
                messages.append({"role": "tool", "tool_call_id": pf["id"], "content": tool_results.for_model("web_fetch", result)})
            if urls:
                fresh_question = False      # the page is the source; no web pre-search / round-1 guard
            # A connected MCP tool that covers the question (its description shares a
            # word with it: "weather") gets the first shot: no pre-search, round 1
            # calls it, and the guard only adds a web search if it did not look
            # anything up. Asked for a 5-day forecast with Xweather connected, the
            # pre-search ran first and the forecast tool second (2026-10-25).
            mcp_lookups = mcp_tools_for(user_message, all_tools) if fresh_question else []
            if mcp_lookups:
                logger.info("Time-sensitive question left to round 1: MCP tool(s) cover it: %s", mcp_lookups)
            if fresh_question and get_settings().agent_pre_search and not mcp_lookups:
                # Time-sensitive questions get the current month/year in the query:
                # with the user's bare words ("Who is the current PM of the UK?")
                # engines ranked 2024 pages first and the answer went stale (politics
                # 44 -> 28/45); the model's own queries carried the date.
                # Not for version questions: they get release tables (agent/release_facts.py),
                # and "... PostgreSQL October 2026" pulled beta announcements (19.0 Beta 4).
                dated = (not entities and not _VERSION_Q.search(user_message) and not _VERSION_Q.search(auto_query)
                         and not re.search(r"\b20\d\d\b", auto_query))
                q = f"{auto_query.rstrip('?. ')} {time.strftime('%B %Y')}" if dated else auto_query
                pre = _auto_search_call(q)
                logger.info("Pre-search for a time-sensitive / unfamiliar-name question: %r", q)
                yield pre
                result = await execute_tool(
                    tool_name="web_search", tool_args=pre["args"], memory_manager=self.memory_manager,
                    project_id=self.project_id, session_id=self.session_id, last_assistant_text="",
                    interactive=self.interactive, host_exec=self.host_exec, channel=self.tool_channel,
                )
                web_evidence.update(evidence_from("web_search", pre["args"], result))
                yield {"type": "tool_result", "name": "web_search", "result": result, "tool_id": pre["id"],
                       "is_error": tool_results.is_error(result)}
                messages.append({"role": "assistant", "content": "", "tool_calls": [{
                    "id": pre["id"], "type": "function",
                    "function": {"name": "web_search", "arguments": json.dumps(pre["args"])}}]})
                messages.append({"role": "tool", "tool_call_id": pre["id"],
                                 "content": tool_results.for_model("web_search", result)})
                fresh_question = False          # nothing left for the round-1 guard to do
                pre_searched = True             # round 1 keeps thinking: it reasons over dated evidence
            # Web lookup budget for a chat turn (AGENT_WEB_BUDGET): asked for every Ohio
            # district with both candidates, the agent searched district by district
            # with guessed names - 48 lookups, 3 minutes, no answer it could stand
            # behind (2026-10-02). Past the budget it must answer from what it has.
            web_budget = self.web_budget if self.web_budget is not None else (
                get_settings().agent_web_budget if self.interactive else 0)
            # A survey turn may only find the list and hand the work to research_batch:
            # with the note alone the agent still researched 35 states inline (R8, 3 of 3 runs).
            survey = self.interactive and "create_task" in tool_names and is_survey_request(user_message)
            if survey:
                web_budget = min(web_budget or SURVEY_WEB_BUDGET, SURVEY_WEB_BUDGET)
            survey_handed_off = False
            web_calls = 1 if pre_searched else 0
            wrap_up = False
            # Tool results pile up inside a turn; keep the prompt inside the model's
            # window (agent/context_fit.py). On a server-reported overflow the round is
            # re-fitted with the server's own token count and retried once.
            ctx_window = context_fit.context_window(self.provider)
            ctx_calibration, ctx_retried = 1.0, False
            empty_nudged = False
            while iterations < iteration_limit:
                iterations += 1
                round_kw = extra_kw
                # Thinking pays off for deciding what to look up; once tool results
                # are in, the answer round runs with thinking off - it was the round
                # that most often ended with the answer stuck in the reasoning (a
                # whole extra non-streamed finalize call) and the bulk of the tokens.
                if agent_extra and results_seen and not get_settings().agent_thinking_after_tools \
                        and not (pre_searched and iterations == 1):
                    round_kw = {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
                guard_round = fresh_question and iterations == 1
                if wrap_up and not (survey and not survey_handed_off):
                    round_kw = {**round_kw, "extra_body": {**(round_kw.get("extra_body") or {}), "tool_choice": "none"}}
                self._progress()
                if ctx_window:
                    fit = context_fit.fit_messages(messages, ctx_window, all_tools, calibration=ctx_calibration)
                    if fit["trimmed"] or fit.get("dropped"):
                        logger.info("Context fit: shrank %d tool result(s), dropped %d old round(s), "
                                    "~%d -> ~%d tokens (budget %d)", fit["trimmed"], fit.get("dropped", 0),
                                    fit["before"], fit["after"], fit["budget"])
                ctx_overflow = None
                tool_calls_this_round: list[dict] = []
                current_text = ""
                round_reasoning = ""
                round_finish = None

                if stream:
                    # Streaming mode. A reply that starts like a textual tool
                    # call ("{", "```", "<tool_call") is held back until the
                    # round ends so it can be recovered as a real call
                    # instead of shown to the user (agent/text_tool_calls.py).
                    stream_error = False
                    hold: bool | None = None
                    held = ""
                    async for chunk in self.provider.chat(
                        messages=messages,
                        tools=all_tools,
                        stream=True,
                        **_with_sampling(round_kw),
                    ):
                        self._progress()
                        if chunk["type"] == "text_delta":
                            current_text += chunk["content"]
                            if guard_round:
                                held += chunk["content"]
                                continue
                            if hold is False:
                                yield chunk
                                continue
                            held += chunk["content"]
                            hold = might_be_tool_call(held)
                            if hold is False:
                                yield {"type": "text_delta", "content": held}
                                held = ""
                        elif chunk["type"] == "tool_call":
                            tool_calls_this_round.append(chunk)
                            yield chunk
                        elif chunk["type"] == "error":
                            ctx_overflow = None if ctx_retried else context_fit.context_overflow(chunk.get("message"))
                            if not ctx_overflow:
                                yield chunk
                            stream_error = True
                        elif chunk["type"] == "done":
                            round_reasoning = chunk.get("reasoning") or ""
                            round_finish = chunk.get("finish_reason")
                    if ctx_overflow:
                        ctx_window, ctx_calibration, ctx_retried = self._recalibrate(ctx_overflow, messages, all_tools)
                        iterations -= 1
                        continue
                    if held and not stream_error and not tool_calls_this_round:
                        recovered = recover_tool_calls(held, tool_names)
                        if recovered:
                            logger.info("Recovered %d tool call(s) the model wrote as text: %s",
                                        len(recovered), [c["name"] for c in recovered])
                            tool_calls_this_round = recovered
                            current_text = ""
                            for tc in recovered:
                                yield tc
                            held = ""
                    if guard_round and not stream_error and not _has_web_call(tool_calls_this_round):
                        auto = _auto_search_call(auto_query)
                        logger.info("Time-sensitive question answered without a web search - searching for it")
                        tool_calls_this_round.append(auto)
                        current_text = held = ""
                        yield auto
                    if held:
                        yield {"type": "text_delta", "content": held}
                    if stream_error:
                        break
                else:
                    # Non-streaming mode
                    try:
                        response = await self.provider.chat_complete(
                            messages=messages,
                            tools=all_tools,
                            **_with_sampling(round_kw),
                        )
                    except Exception as e:
                        ctx_overflow = None if ctx_retried else context_fit.context_overflow(str(e))
                        if not ctx_overflow:
                            raise
                        ctx_window, ctx_calibration, ctx_retried = self._recalibrate(ctx_overflow, messages, all_tools)
                        iterations -= 1
                        continue
                    current_text = response.get("content", "")
                    round_reasoning = response.get("reasoning") or ""
                    tool_calls_this_round = response.get("tool_calls", [])
                    if current_text and not tool_calls_this_round:
                        recovered = recover_tool_calls(current_text, tool_names)
                        if recovered:
                            logger.info("Recovered %d tool call(s) the model wrote as text: %s",
                                        len(recovered), [c["name"] for c in recovered])
                            tool_calls_this_round = recovered
                            current_text = ""
                    if guard_round and not _has_web_call(tool_calls_this_round):
                        logger.info("Time-sensitive question answered without a web search - searching for it")
                        tool_calls_this_round = list(tool_calls_this_round) + [_auto_search_call(auto_query)]
                        current_text = ""
                    if current_text:
                        yield {"type": "text_delta", "content": current_text}
                    # Streaming mode yields tool_call chunks as they arrive.
                    # Mirror that here so consumers see the same event
                    # stream — without this, the job handler's tool counter
                    # and plan-step progress matching never fire for
                    # autonomous tasks (observed: tool_calls_observed=1 on
                    # a 500-tool-call run).
                    for tc in tool_calls_this_round:
                        yield {"type": "tool_call", "name": tc.get("name"),
                               "args": tc.get("args", {}), "id": tc.get("id")}

                if wrap_up and survey and not survey_handed_off and tool_calls_this_round:
                    # the survey hand-off round: only create_task may run
                    kept = [c for c in tool_calls_this_round if c.get("name") == "create_task"]
                    if len(kept) != len(tool_calls_this_round):
                        logger.info("Survey turn - dropping %d non-create_task call(s)",
                                    len(tool_calls_this_round) - len(kept))
                    tool_calls_this_round = kept
                    survey_handed_off = bool(kept)
                elif wrap_up and tool_calls_this_round:
                    # llama.cpp may not enforce tool_choice "none": the budget is ours
                    logger.info("Web budget spent - dropping %d more tool call(s)", len(tool_calls_this_round))
                    tool_calls_this_round = []
                    if not (current_text or "").strip() and not round_reasoning.strip():
                        round_reasoning = "(I have made enough lookups; I answer from the results above.)"
                if (not tool_calls_this_round and not (current_text or "").strip()
                        and round_reasoning.strip()):
                    # A thinking model ended its turn with the answer inside its
                    # reasoning and no reply text (seen ~1 in 10 with a 9B model).
                    if stream:
                        # Streamed: the answer appears as it is written instead of all at
                        # once at the end (latency harness: first text = total time).
                        final = ""
                        async for piece in self._finalize_stream(messages, round_reasoning, agent_extra, all_tools):
                            final += piece
                            yield {"type": "text_delta", "content": piece}
                    else:
                        final = await self._finalize_from_reasoning(messages, round_reasoning, agent_extra,
                                                                     tools=all_tools)
                        if final:
                            yield {"type": "text_delta", "content": final}
                    if final:
                        current_text = final

                if current_text:
                    # A reply the follow-through round answered stays part of it: the user saw both (streamed).
                    full_response = nudged_text + current_text

                if (not tool_calls_this_round and not current_text.strip()
                        and round_finish in ("length", "empty")):
                    # Gemini via RouteLLM ended the stream with nothing at all when a
                    # file ran past max_tokens; the run then stopped without a word
                    # (iOS bake-off, 2026-10-18).
                    if not empty_nudged and iterations > 1 and iterations < iteration_limit:
                        empty_nudged = True
                        logger.info("Empty reply (finish=%s) mid-task - nudging the model once", round_finish)
                        messages.append({"role": "user", "content": EMPTY_REPLY_NOTICE})
                        continue
                    yield {"type": "text_delta", "content": EMPTY_REPLY_NOTE}
                    current_text = full_response = EMPTY_REPLY_NOTE
                    break

                can_nudge = (not tool_calls_this_round and not wrap_up and nudges < MAX_NUDGES
                             and iterations < iteration_limit and round_finish != "length")
                claimed = unbacked_claim(current_text, user_message, called_tools) if can_nudge else None
                promised = announced_action(current_text) if can_nudge and not claimed else None
                if claimed or promised:
                    # The reply says an action happened that no tool call did, or promises a
                    # step and ends the turn without taking it: one more round to do it.
                    nudges += 1
                    logger.info("Follow-through: %s %r with no tool call - asking for it (%d/%d)",
                                "reply claims" if claimed else "reply ended with",
                                (claimed or (promised, ""))[0][:120], nudges, MAX_NUDGES)
                    messages.append({"role": "assistant", "content": current_text})
                    nudged_text += current_text + "\n\n"
                    messages.append({"role": "user", "content": unbacked_claim_nudge(*claimed) if claimed
                                     else follow_through_nudge(promised)})
                    yield {"type": "text_delta", "content": "\n\n"}
                    continue

                if not tool_calls_this_round:
                    # No tool calls, we're done. A reply that ran into max_tokens
                    # says so instead of ending mid-table: the House breakdown hit
                    # the cap three times in a row, cut off without a word (2026-10-02).
                    if round_finish == "length" and current_text.strip():
                        note = CUT_OFF_NOTE
                        yield {"type": "text_delta", "content": note}
                        current_text += note
                        full_response = current_text
                    break

                # Add assistant message with tool calls to conversation
                assistant_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": current_text or "",
                    "tool_calls": [
                        {
                            "id": tc.get("id", str(uuid.uuid4())),
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": json.dumps(tc.get("args", {})),
                            },
                            # Provider extras (Gemini's thought signature) go back
                            # with the call, or Gemini rejects the next round.
                            **({"extra_content": tc["extra_content"]}
                               if isinstance(tc.get("extra_content"), dict) else {}),
                        }
                        for tc in tool_calls_this_round
                    ],
                }
                messages.append(assistant_msg)

                results_seen = True
                # Execute each tool call
                for tc in tool_calls_this_round:
                    tool_name = tc["name"]
                    tool_args = tc.get("args", {})
                    tool_id = tc.get("id", str(uuid.uuid4()))
                    # Hiding a tool from the model doesn't stop it naming one it knows
                    # (or was told to use by a page it read), so a restricted turn
                    # refuses here too.
                    not_offered = self.only_tools is not None and tool_name not in self.only_tools
                    if not not_offered:
                        called_tools.add(tool_name)

                    logger.info(f"Executing tool: {tool_name} with args: {tool_args}")
                    # Find the most recent assistant text for save_last_response
                    last_assistant_text = ""
                    for _m in reversed(messages):
                        if _m.get("role") == "assistant" and _m.get("content"):
                            last_assistant_text = _m["content"]
                            break
                    if not_offered:
                        logger.warning("Refused %s: this turn may only use %s", tool_name, sorted(self.only_tools))
                        result = (
                            f"Error: {tool_name} was not run - it is not available in this turn. "
                            + (f"Available: {', '.join(sorted(self.only_tools))}." if self.only_tools
                               else "Answer in text, without tools.")
                        )
                    elif tc.get("args_error") and round_finish == "length":
                        # The cap cut the arguments mid-JSON. "Not valid JSON" made models
                        # resend the same oversized call (iOS bake-off, 2026-10-18).
                        result = CUT_OFF_ARGS_ERROR.format(
                            name=tool_name, cap=get_settings().llm_max_tokens)
                    elif tc.get("args_error"):
                        result = (
                            f"Error: {tool_name} was not run — its {tc['args_error']}. "
                            "Call it again with the arguments as a single JSON object."
                        )
                    else:
                        notify = self._tool_notifier(tool_id, tool_name)
                        cancel_event = asyncio.Event() if self.cancel_events is not None else None
                        if cancel_event is not None:
                            self.cancel_events[tool_id] = cancel_event
                        try:
                            result = await execute_tool(
                                tool_name=tool_name,
                                tool_args=tool_args,
                                memory_manager=self.memory_manager,
                                project_id=self.project_id,
                                session_id=self.session_id,
                                last_assistant_text=last_assistant_text,
                                interactive=self.interactive,
                                host_exec=self.host_exec,
                                channel=self.tool_channel,
                                user_message=recent_user_text,
                                elicit=self.elicit,
                                notify=notify,
                                cancel_event=cancel_event,
                                confirm=self.confirm,
                            )
                        finally:
                            if self.cancel_events is not None:
                                self.cancel_events.pop(tool_id, None)
                    self._progress()
                    if tool_name in ("web_search", "web_fetch"):
                        web_evidence.update(evidence_from(tool_name, tool_args, result))
                    if tool_name in _SAVE_TOOLS and isinstance(tool_args.get("content"), str) \
                            and not tool_results.is_error(result) and _echo_saved(tool_name, tool_args):
                        saved_contents.append(tool_args["content"])
                    if tool_name == "create_task" and not tool_results.is_error(result) \
                            and str(result).startswith(("Task PROPOSED", "Task scheduled")):
                        task_created = True
                        if str(result).startswith("Task PROPOSED"):
                            proposed_tasks.append(str(tool_args.get("name") or "task"))
                    yield {"type": "tool_result", "name": tool_name, "result": result, "tool_id": tool_id,
                           "is_error": tool_results.is_error(result)}

                    # The UI gets the full result; the model gets it capped
                    # (TOOL_RESULT_MAX_CHARS) so one huge reply can't blow the
                    # context window.
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_id,
                        "content": tool_results.for_model(tool_name, result),
                    })

                web_calls += sum(1 for tc in tool_calls_this_round if tc["name"] in ("web_search", "web_fetch"))
                if web_budget and web_calls >= web_budget and not wrap_up:
                    wrap_up = True
                    logger.info("Web budget reached (%d lookups) - asking for the answer now", web_calls)
                    messages.append({"role": "user", "content": (SURVEY_BUDGET_NOTE if survey else WEB_BUDGET_NOTE)
                                     .format(n=web_calls)})

                # Re-anchor: long tool loops bury the original instructions
                # under accumulated tool output and models drift from them
                # (observed: a merge task abandoning its push-every-5 and
                # hunk-only-edits rules mid-run). Periodically re-inject the
                # instructions at full strength.
                if reanchor_text and iterations % reanchor_every == 0:
                    messages.append({
                        "role": "user",
                        "content": (
                            f"[Pantheon harness re-anchor — iteration "
                            f"{iterations} of {iteration_limit}]\n"
                            "Re-read your original instructions before "
                            "continuing:\n\n"
                            f"{reanchor_text}\n\n"
                            "State in one line which step you are on, then "
                            "continue. If you have drifted from these "
                            "instructions or their rules, correct course now."
                        ),
                    })
                if iteration_limit - iterations == 10:
                    messages.append({
                        "role": "user",
                        "content": (
                            "[Pantheon harness notice] Only 10 iterations "
                            "remain in your budget. Bring the work to a safe "
                            "stopping point, update your task ledger (if you "
                            "keep one), and write your final summary — a "
                            "truncated run with a current ledger is "
                            "resumable; one without is not."
                        ),
                    })

            # A survey turn that only DESCRIBED the research_batch task (5 of 6 runs with
            # the hand-off alone) gets the proposal filed for it.
            if survey and not task_created and full_response:
                note = await self._propose_research_batch(user_message, web_evidence)
                if note:
                    full_response += note
                    yield {"type": "text_delta", "content": note}

            # "Done, saved to X" is not an answer: asked to research and save, the
            # model often replied with only that (2026-10-03, 4 of 10 research runs).
            # The user then gets what was saved.
            if saved_contents and _only_saved_note(full_response):
                shown = "\n\n---\n\n" + "\n\n".join(saved_contents)[:SAVED_SHOWN_MAX]
                full_response += shown
                yield {"type": "text_delta", "content": shown}

            # An answer built on web results but citing nothing gets the URLs
            # whose text holds its key facts (agent/sources.py).
            if full_response and web_evidence and get_settings().answer_sources and not has_url(full_response):
                picked = pick_sources(full_response, web_evidence)
                if picked:
                    tail = "\n\nSources:\n" + "\n".join(f"- {u}" for u in picked)
                    full_response += tail
                    yield {"type": "text_delta", "content": tail}

            # A proposal waits for a click in the Tasks tab; a reply that does not say so
            # leaves the user waiting on a task that never starts (an image request, 2026-10).
            if proposed_tasks and full_response and "approv" not in full_response.lower():
                names = ", ".join(f"*{n}*" for n in proposed_tasks)
                note = (f"\n\n**Waiting for your approval:** {names} - open the Tasks tab to approve or edit it. "
                        "It does not run until then.")
                full_response += note
                yield {"type": "text_delta", "content": note}

            # Distinguish natural completion (model stopped calling tools)
            # from hitting the iteration cap mid-work — callers must not
            # present a truncated run as a finished one, and neither may the
            # chat: the run used to end on the last mid-work narration line.
            truncated = (iterations >= iteration_limit
                         and bool(tool_calls_this_round))
            if truncated:
                logger.warning(
                    "Agent loop truncated at iteration cap (%d) with tool "
                    "calls still pending — work is incomplete.", iteration_limit,
                )
                note = STEP_LIMIT_NOTE.format(n=iterations)
                yield {"type": "text_delta", "content": note}
                full_response += note

            # Save assistant response
            if full_response:
                self._add_working_message("assistant", full_response)
            yield {"type": "done", "full_response": full_response,
                   "iterations": iterations, "truncated": truncated}

        except Exception as e:
            logger.error(f"Agent error: {e}", exc_info=True)
            yield {"type": "error", "message": str(e)}

    def _tool_notifier(self, tool_id: str, tool_name: str):
        """The `notify` callback for one tool call: forwards an MCP task's
        progress to the chat UI tagged with the call it belongs to."""
        if self.tool_status is None:
            return None
        tool_status = self.tool_status

        async def notify(status: dict[str, Any]) -> None:
            await tool_status(tool_id, tool_name, status)
        return notify

    @staticmethod
    def _progress() -> None:
        """Tell the job stall watchdog (if running under one) we're alive."""
        from utils.progress import report_progress
        report_progress()

    @staticmethod
    def _recalibrate(overflow: tuple[int, int], messages: list[dict], tools: list[dict]) -> tuple[int, float, bool]:
        """After "request (N tokens) exceeds the available context size (M tokens)": use the
        server's window and scale our estimate by how far off it was, for one retry."""
        n_prompt, n_ctx = overflow
        est = max(1, context_fit.estimate(messages, tools))
        logger.warning("Context overflow: the server counted %d tokens against a %d-token window "
                       "(estimated %d) - re-fitting and retrying the round once", n_prompt, n_ctx, est)
        return n_ctx, max(1.0, n_prompt / est), True

    async def _finalize_from_reasoning(self, messages: list[dict], reasoning: str,
                                       agent_extra: dict | None, tools: list[dict] | None = None) -> str:
        """Ask once more for the reply itself: thinking off, tool calls off, with
        the model's own reasoning handed back as working notes. Returns '' on
        failure so the caller falls back to the old behaviour.

        The round's tools are sent again with tool_choice "none" rather than
        dropped: templates render tools at the top of the prompt, so dropping
        them made this call recompute the whole prompt (~5K tokens, 3 s on a
        9B model) instead of reusing the round's KV cache."""
        notes = reasoning.strip()[-8000:]
        msgs = messages + [
            {"role": "assistant", "content": "(my working notes)\n" + notes},
            {"role": "user", "content": "Write your reply to my request above now, based on your "
                                        "working notes. Reply directly; do not call tools."},
        ]
        context_fit.fit_messages(msgs, context_fit.context_window(self.provider), tools)
        extra = {"chat_template_kwargs": {"enable_thinking": False}} if agent_extra else {}
        if tools:
            extra["tool_choice"] = "none"
        try:
            kw = {"extra_body": extra} if extra else {}
            r = await self.provider.chat_complete(messages=msgs, tools=tools or None, **_with_sampling(kw))
            text = (r.get("content") or "").strip()
            logger.info("Finalized an empty thinking-mode reply (%d chars)", len(text))
            return text
        except Exception as e:
            logger.warning("Finalize round failed: %s", e)
            return ""

    async def _finalize_stream(self, messages: list[dict], reasoning: str, agent_extra: dict | None,
                               tools: list[dict] | None):
        """Streaming twin of _finalize_from_reasoning: yields the reply's text as it arrives."""
        notes = reasoning.strip()[-8000:]
        msgs = messages + [
            {"role": "assistant", "content": "(my working notes)\n" + notes},
            {"role": "user", "content": "Write your reply to my request above now, based on your "
                                        "working notes. Reply directly; do not call tools."},
        ]
        context_fit.fit_messages(msgs, context_fit.context_window(self.provider), tools)
        extra = {"chat_template_kwargs": {"enable_thinking": False}} if agent_extra else {}
        if tools:
            extra["tool_choice"] = "none"
        kw = {"extra_body": extra} if extra else {}
        n = 0
        try:
            async for chunk in self.provider.chat(messages=msgs, tools=tools or None, stream=True, **_with_sampling(kw)):
                if chunk.get("type") == "text_delta" and chunk.get("content"):
                    n += len(chunk["content"])
                    yield chunk["content"]
        except Exception as e:
            logger.warning("Finalize round failed: %s", e)
        logger.info("Finalized an empty thinking-mode reply (%d chars, streamed)", n)

    async def run_autonomous(self, task_description: str) -> str:
        """Run a task autonomously (no streaming, returns final response).

        Raises RuntimeError when the loop ends with an error event and no
        ``done`` — returning "" there made jobs report success on LLM
        failures.
        """
        full_response = ""
        error: str | None = None
        got_done = False
        async for event in self.chat(task_description, stream=False):
            if event["type"] == "done":
                got_done = True
                full_response = event.get("full_response", "")
                self.last_run = {"iterations": event.get("iterations"),
                                 "truncated": bool(event.get("truncated"))}
            elif event["type"] == "error":
                error = event.get("message") or "unknown agent error"
        if error and not got_done:
            raise RuntimeError(f"Agent error: {error}")
        # Chat apps that show raw symbols get plain text even when the model
        # wrote Markdown anyway (it mostly does; see utils/plain_text).
        if self.channel and full_response:
            try:
                from utils.user_profile import reply_style
                style = reply_style(self.channel)
                if style and style["plain"]:
                    from utils.plain_text import markdown_to_plain
                    full_response = markdown_to_plain(full_response)
            except Exception:
                logger.warning("plain-text conversion failed - sending the reply as written", exc_info=True)
        return full_response
