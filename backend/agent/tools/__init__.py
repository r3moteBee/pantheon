"""Agent tools: schemas the model sees and the dispatcher that runs them.

Each domain module (memory, files, artifacts, web, sources, tasks, skills,
images, code, build, github, git, finance, writing) holds its tools' ``SCHEMAS`` next to
their handlers, registered with ``@tool`` (see ``registry``). To add a
tool: put its schema in the module's ``SCHEMAS``, write an
``@tool("name")`` handler ``(ctx, tool_name, tool_args)``, add the name to
``_ORDER`` below, then regenerate docs/tools.md.
"""
from __future__ import annotations

import logging
from typing import Any

from agent.tools.registry import ToolContext, resolve
from agent.tools import (  # noqa: F401  (imported to register their tools)
    artifacts, build, code, files, finance, git, github, images, memory, skills,
    sources, tasks, web, workspace, writing,
)
# Re-exported for callers that import helpers from agent.tools.
from agent.tools.web import _web_fetch, _web_search, _ddg_search  # noqa: F401
from agent.tools.images import _generate_image_tool  # noqa: F401
from agent.tools.workspace import (  # noqa: F401
    _get_workspace_base, _safe_workspace_path, _PRECOMMIT_MARKER, _install_precommit_hook,
    _repo_checkout_dir, _resolve_repo_checkout, _git_auth_env, _run_git_cmd,
)

logger = logging.getLogger(__name__)

# Tools that execute arbitrary code/commands on the host. Gated per-context
# by AgentCore(host_exec=...) — see config.agent_host_exec.
HOST_EXEC_TOOLS = frozenset({
    "code_execute", "run_command",
    "git_sync_repo", "git_status", "git_create_branch",
    "git_merge", "git_commit", "git_push_pr",
    "start_autoresearch",   # queues a job that runs a benchmark command on the host
})

# Messaging-app turns (Telegram, Slack, Discord, Matrix, Mattermost) relay
# messages from chat-app users: allowlisted, but not the web UI's signed-in
# user, and one leaked bot token away from a stranger. They never get host
# exec (whatever AGENT_HOST_EXEC says) nor these destructive / persistent-change
# tools; AgentCore hides them and execute_tool refuses them. GitHub repo writes
# are refused inside the github tool (agent/tools/github.py WRITE_ACTIONS).
BOT_BLOCKED_TOOLS = HOST_EXEC_TOOLS | frozenset({
    "delete_artifact", "rerun_job", "create_skill",
    "approve_merge", "force_merge", "reject_merge", "start_coding_task",  # legacy names
})
# merge_topics actions a bot turn may still run.
BOT_MERGE_ACTIONS = frozenset({"list"})


def is_bot_channel(channel: str | None) -> bool:
    """True for a messaging-app turn (channel set and not the web chat)."""
    return bool(channel) and channel != "web"


def bot_refusal(tool_name: str, tool_args: dict[str, Any] | None, channel: str | None) -> str | None:
    """The refusal text for a tool a messaging-app turn may not run, else None."""
    if not is_bot_channel(channel):
        return None
    blocked = tool_name in BOT_BLOCKED_TOOLS or (
        tool_name == "merge_topics"
        and str((tool_args or {}).get("action") or "").strip() not in BOT_MERGE_ACTIONS)
    if not blocked:
        return None
    return (f"{tool_name} isn't available from {channel}: it changes or deletes things, or runs code "
            "on the host, so it only runs from the web chat. Tell the user what you would do so they "
            "can do it there.")


# Tools that act on the project's bound GitHub repo. A project without one isn't shown them (~1.3K prompt
# tokens per model call); see repo_bound(). Hiding never grants anything: the tools refuse unbound projects.
# Exception: a project with local repos (has_local_repos) or a local coding task gets the git_* tools.
REPO_TOOLS = frozenset({
    "github", "git_sync_repo", "git_status", "git_create_branch", "git_merge", "git_commit", "git_push_pr",
})


def repo_bound(project_id: str | None) -> bool:
    """Whether the project has a GitHub repo for the REPO_TOOLS to work on. A failed lookup counts as
    bound, so a broken lookup never hides tools."""
    try:
        from api.connections import get_project_repo_for_tools
        return get_project_repo_for_tools(project_id or "default") is not None
    except Exception:
        logger.debug("repo binding lookup failed for %s", project_id, exc_info=True)
        return True


def has_local_repos(project_id: str | None) -> bool:
    """Whether the project keeps code in local repos (integrations/local_repos), which the git_* tools
    work on without a GitHub binding. Never raises."""
    try:
        from integrations.local_repos import names
        return bool(names(project_id or "default"))
    except Exception:
        logger.debug("local repo lookup failed for %s", project_id, exc_info=True)
        return False


# The order the model sees the tools in (kept stable across refactors).
_ORDER = ['remember', 'recall', 'create_graph_node', 'link_concepts', 'read_file', 'write_file', 'list_workspace_files', 'web_search', 'web_fetch', 'create_task', 'send_telegram', 'index', 'link_topic_similarity', 'merge_topics', 'rerun_job', 'get_self_documentation', 'create_skill', 'list_source_adapters', 'ingest_source', 'batch_ingest_sources', 'extract_topics', 'save_last_response', 'show_file', 'download_file', 'generate_image', 'get_job_status', 'list_recent_jobs', 'consolidate_memory', 'code_execute', 'run_command', 'run_build', 'github', 'save_to_artifact', 'update_artifact', 'read_artifact', 'list_artifacts', 'delete_artifact', 'batch_convert_documents', 'git_sync_repo', 'git_status', 'git_create_branch', 'git_merge', 'git_commit', 'git_push_pr', 'analyze_company_financials', 'compare_company_strategy_and_risks', 'analyze_earnings_call', 'start_autoresearch', 'writing_voice']

# Retired names: still dispatched (their handlers are registered) so skills
# and task plans written against them keep working, but not shown to the
# model. github/merge_topics/index/create_task(job_type='coding_task')
# replace them; batch_convert_documents covers convert_document and
# ingest_source covers save_transcript_artifact.
LEGACY_TOOLS = frozenset(['approve_merge', 'convert_document', 'force_merge', 'github_create_branch', 'github_create_pr', 'github_delete_branch', 'github_list_branches', 'github_list_connections', 'github_list_directory', 'github_list_pulls', 'github_merge_pr', 'github_read_file', 'github_write_files', 'index_artifact', 'index_workspace', 'list_merge_proposals', 'reject_merge', 'save_transcript_artifact', 'start_coding_task'])

_BY_NAME = {s["function"]["name"]: s for m in (
    memory, files, artifacts, web, sources, tasks, skills, images, code, build, github, git, finance, writing,
) for s in getattr(m, "SCHEMAS", [])}
TOOL_SCHEMAS: list[dict[str, Any]] = [_BY_NAME[n] for n in _ORDER] + [
    s for n, s in _BY_NAME.items() if n not in _ORDER and n not in LEGACY_TOOLS]


def host_exec_allowed(context: str) -> bool:
    """Whether host-exec tools are offered in ``context``.

    context: "interactive" (web UI chat, coding_task) or "background"
    (autonomous/scheduled jobs, iteration loops, messaging bots).
    """
    from config import get_settings
    mode = (get_settings().agent_host_exec or "interactive").strip().lower()
    if mode == "never":
        return False
    if mode == "always":
        return True
    return context == "interactive"


def get_all_tool_schemas(project_id: str | None = None) -> list[dict[str, Any]]:
    """Return built-in tools + browser tools (if enabled) + any MCP-provided tools.

    project_id is accepted for back-compat but ignored — MCP servers are
    enabled globally now (per-project enablement was removed).
    """
    schemas = list(TOOL_SCHEMAS)
    # run_build only where a builder is configured, listing its toolchains.
    from builder import builder_enabled
    if builder_enabled():
        schemas = [build.current_schema() if s["function"]["name"] == "run_build" else s for s in schemas]
    else:
        schemas = [s for s in schemas if s["function"]["name"] != "run_build"]
    try:
        from agent.browser_tools import browser_enabled, BROWSER_TOOL_SCHEMAS
        if browser_enabled():
            schemas.extend(BROWSER_TOOL_SCHEMAS)
    except Exception as e:
        logger.debug("Browser tools unavailable: %s", e)
    try:
        from mcp_client.manager import get_mcp_manager
        mgr = get_mcp_manager()
        mcp_schemas = mgr.get_all_tool_schemas() or []
        if mcp_schemas:
            schemas.extend(mcp_schemas)
            logger.debug("Added %d MCP tools to agent schema", len(mcp_schemas))
    except Exception as e:
        logger.debug("No MCP tools available: %s", e)
    return schemas


async def execute_tool(
    tool_name: str,
    tool_args: dict[str, Any],
    memory_manager: Any,
    project_id: str | None = None,
    session_id: str | None = None,
    last_assistant_text: str = "",
    interactive: bool = False,
    host_exec: bool = False,
    channel: str | None = None,
    user_message: str = "",
    elicit: Any = None,
    notify: Any = None,
    cancel_event: Any = None,
    confirm: Any = None,
) -> str:
    """Execute a tool call and return the result as a string.

    ``interactive`` is True only for turns driven by a person in the web UI;
    it gates actions that assume the user just approved something.
    ``host_exec`` must be the caller's AgentCore.host_exec: host-execution
    tools are refused here too, not only hidden from the schema.
    ``elicit`` (mcp_client.elicitation.Elicitor, web chat only) lets an MCP
    server ask the user for input mid-call; ``notify`` / ``cancel_event``
    carry an MCP background task's progress to the UI and the user's cancel
    back (mcp_client.tasks).
    """
    refusal = bot_refusal(tool_name, tool_args, channel)
    if refusal:
        return refusal
    if tool_name in HOST_EXEC_TOOLS and not host_exec:
        return (
            f"Tool '{tool_name}' is disabled in this context "
            "(host command execution is only available in "
            "interactive chat; see AGENT_HOST_EXEC)."
        )
    try:
        # Route MCP tool calls through the MCP manager
        if tool_name.startswith("mcp_"):
            try:
                from mcp_client import task_store
                from mcp_client.manager import get_mcp_manager
                mgr = get_mcp_manager()
                # Where a background task's result belongs if Pantheon
                # restarts before it finishes (task_store / resume_tasks).
                ctx = {"session_id": session_id, "project_id": project_id, "tool": tool_name} if session_id else None
                token = task_store.CALL_CONTEXT.set(ctx)
                try:
                    return await mgr.execute_tool(tool_name, tool_args, elicit=elicit, notify=notify,
                                                  cancel_event=cancel_event, confirm=confirm)
                finally:
                    task_store.CALL_CONTEXT.reset(token)
            except Exception as e:
                logger.error("MCP tool dispatch failed for '%s': %s", tool_name, e)
                return f"MCP tool error: {e}"

        handler = resolve(tool_name)
        if handler is None:
            return f"Unknown tool: {tool_name}"
        ctx = ToolContext(
            memory_manager=memory_manager,
            project_id=project_id,
            session_id=session_id,
            last_assistant_text=last_assistant_text,
            interactive=interactive,
            host_exec=host_exec,
            channel=channel,
            user_message=user_message if interactive and not is_bot_channel(channel) else "",
        )
        return await handler(ctx, tool_name, tool_args)
    except Exception as e:
        logger.error(f"Tool '{tool_name}' error: {e}", exc_info=True)
        return f"Error executing {tool_name}: {str(e)}"
