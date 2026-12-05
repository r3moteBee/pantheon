"""coding_task handler — long-form coding work in the background.

Payload shape:
    {
      "task_description": str,    # what to build / fix / change
      "coding_context": str,      # tech stack / file layout / conventions
      "branch_name": str,         # optional explicit branch; else auto
      "base_branch": str,         # optional override; else repo default
      "local_repo": str,          # optional: work in this local repo (integrations/local_repos)
    }

Local mode (``local_repo`` given, or the project has no GitHub repo bound):
the agent works in a git repo kept in Pantheon at repos/local/<name>/
(created if new; name from the title when not given). Leftover changes are
committed when the agent stops, the repo is mirrored to artifacts
<slug>/<name>/, and a PR is opened only if the repo was published to GitHub.

Otherwise resolves the project's bound repo via api/connections.get_project_repo_for_tools.
Builds an agent loop with:
  * code_execute (sandbox)
  * the github tool (read_file / list_directory,
    create_branch / write_files / create_pr)
A coding-specific system prompt that includes the supplied
coding_context and the repo's owner/repo/branch.

On completion: opens a PR (if files were changed), saves a one-page
summary as a chat-export artifact, writes a memory note pointing at
the PR, and returns:
    {session_id, branch, files_changed, pr_url, artifact_id, summary}
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from jobs.context import AGENT_MAX_QUIET_SECONDS, JobContext, pinger_for
from jobs.handlers import register

logger = logging.getLogger(__name__)


def _slug(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (s or "").strip().lower()).strip("-")
    return s[:60] or "task"


@register("coding_task", default_timeout_seconds=1800,
          description="Background coding agent — branch, edit, commit, open PR.")
async def handle_coding_task(ctx: JobContext) -> dict[str, Any]:
    pl = ctx.payload or {}
    task = pl.get("task_description") or ctx.description or ""
    if not task:
        return {"status": "skipped", "reason": "no task_description"}

    coding_context = pl.get("coding_context") or ""
    desired_branch = pl.get("branch_name") or f"agent/{_slug(ctx.title or task)[:40]}-{ctx.job_id[:6]}"
    base_branch_override = pl.get("base_branch")

    # Resolve repo binding for the project
    await ctx.heartbeat(progress="Resolving repo binding…")
    from api.connections import get_project_repo_for_tools, get_token, mark_used
    local_name = (pl.get("local_repo") or "").strip()
    spec = None if local_name else get_project_repo_for_tools(ctx.project_id)
    if not spec:
        from integrations.local_repos import suggest_name
        return await _run_local(ctx, task, coding_context, local_name or suggest_name(ctx.title or task),
                                pl.get("branch_name"), base_branch_override)
    token = get_token(spec["connection_id"])
    if not token:
        return {"status": "failed",
                "error": "Bound connection has no stored token."}
    owner, repo = spec["owner"], spec["repo"]
    base_branch = base_branch_override or spec["default_branch"] or "main"

    # Build agent + memory
    session_id = f"coding-{ctx.job_id[:8]}-{uuid.uuid4().hex[:6]}"
    ctx.update_result({"session_id": session_id})
    await ctx.heartbeat(progress="Loading memory + agent…")

    from agent.core import AgentCore
    from memory.manager import create_memory_manager
    from models.provider import get_provider_for
    provider = get_provider_for("code")
    memory = create_memory_manager(
        project_id=ctx.project_id, session_id=session_id, provider=provider,
    )
    from agent.tools import host_exec_allowed
    agent = AgentCore(
        provider=provider, memory_manager=memory,
        project_id=ctx.project_id, session_id=session_id,
        host_exec=host_exec_allowed("interactive"),
    )

    # Coding-specific system prompt — opinionated and concrete
    checkout_rel = f"repos/{owner}__{repo}"
    sys_extra = (
        f"You are a background coding agent working on repository {owner}/{repo}.\n"
        f"Base branch: {base_branch}\n"
        f"Working branch: {desired_branch} (will be created if it does not exist)\n\n"
        "Available tools: git_sync_repo (clone/update the repo locally), "
        "run_command (shell in the checkout — deps, tests, linters), "
        "git_create_branch, git_merge, git_status, git_commit, git_push_pr, "
        "read_file/write_file (workspace files), plus the `github` API tool "
        "(actions read_file, list_directory, write_files, create_pr) as a "
        "fallback for trivial single-file edits.\n\n"
        "PROCESS (local-first — work in a real checkout so you can run the tests):\n"
        f"  1. git_sync_repo — clones {owner}/{repo} into the workspace at "
        f"     '{checkout_rel}/'.\n"
        f"  2. git_create_branch '{desired_branch}'.\n"
        "  3. Explore and read code with run_command (ls/grep/cat execute "
        f"     inside the checkout) or read_file('{checkout_rel}/<path>'). "
        "     Don't guess at code you haven't read.\n"
        f"  4. Edit files with write_file('{checkout_rel}/<path>', ...).\n"
        "  5. TEST before committing: use run_command to install "
        "     dependencies and run the repo's test suite (pytest, npm "
        "     test, etc. — raise timeout_seconds for slow suites). Iterate "
        "     until green. If the repo has no test suite, at minimum "
        "     syntax-check / import-check every file you changed.\n"
        "  6. git_commit per logical change (only the files you touched), "
        f"     then git_push_pr to open a PR into {base_branch}. Title "
        "     should be concise; body should summarize the change and the "
        "     test results.\n"
        "  7. Reply with a short summary of what you did, the test "
        "     outcome, and the PR URL.\n"
    )
    if coding_context.strip():
        sys_extra += f"\nPROJECT CONTEXT:\n{coding_context}\n"

    full_prompt = (
        f"{sys_extra}\n\n"
        f"TASK:\n{task}\n"
    )

    await ctx.heartbeat(progress="Running coding agent loop…")
    async with pinger_for(ctx, interval=30.0, max_quiet=AGENT_MAX_QUIET_SECONDS):
        result_text = await agent.run_autonomous(full_prompt) or ""

    if ctx.cancel_requested():
        return {"status": "cancelled", "session_id": session_id,
                "summary": (result_text or "")[:400]}

    # Try to extract a PR URL the agent reported
    pr_url = None
    m = re.search(r"https?://github\.com/[^\s)\]]+/pull/\d+", result_text or "")
    if m:
        pr_url = m.group(0)
    mark_used(spec["connection_id"])

    # Save a summary artifact
    await ctx.heartbeat(progress="Saving summary artifact…")
    artifact_id = None
    try:
        from artifacts.store import get_store, project_slug
        from artifacts import embedder
        proj = project_slug(ctx.project_id)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        body = (
            f"# Coding task: {ctx.title or _slug(task)}\n\n"
            f"_Job `{ctx.job_id[:8]}` on {today}_\n\n"
            f"**Repo:** `{owner}/{repo}` · **Base:** `{base_branch}` · **Branch:** `{desired_branch}`\n\n"
            f"## Task\n\n{task}\n\n"
            + (f"## PR\n\n{pr_url}\n\n" if pr_url else "")
            + f"## Agent summary\n\n{result_text or '(no summary returned)'}\n"
        )
        a = get_store().create(
            project_id=ctx.project_id,
            path=f"{proj}/coding/{today}-{_slug(ctx.title or task)}.md",
            content=body,
            content_type="text/markdown",
            title=f"Coding: {ctx.title or _slug(task)}",
            tags=["coding-task"] + (["pr-opened"] if pr_url else []),
            source={"kind": "coding_task", "job_id": ctx.job_id,
                    "owner": owner, "repo": repo, "branch": desired_branch,
                    "pr_url": pr_url},
            edited_by=f"job:{ctx.job_id[:8]}",
        )
        artifact_id = a["id"]
        embedder.schedule_embed(artifact_id, ctx.project_id, immediate=True)
    except Exception as e:
        logger.exception("coding_task: artifact save failed: %s", e)

    return {
        "status": "ok",
        "session_id": session_id,
        "owner": owner, "repo": repo,
        "branch": desired_branch,
        "base_branch": base_branch,
        "pr_url": pr_url,
        "artifact_id": artifact_id,
        "summary": (result_text or "")[:1500],
    }


async def _run_local(ctx: JobContext, task: str, coding_context: str, name: str,
                     branch_name: str | None, base_override: str | None) -> dict[str, Any]:
    """coding_task in a local repo kept in Pantheon (see module docstring)."""
    from integrations import local_repos as lr
    try:
        name = lr.validate_name(name)
        d, created = await lr.ensure(ctx.project_id, name)
        before = await lr.info(ctx.project_id, name)
    except lr.LocalRepoError as e:
        return {"status": "failed", "error": str(e)}
    linked = before["linked"]
    rel = before["path"]
    folder = before["artifact_folder"]
    base_branch = base_override or (linked or {}).get("default_branch") or before["branch"]
    # Linked to GitHub: a branch + PR like a bound repo. Purely local: commit
    # on the current branch (main) unless a branch was asked for.
    work_branch = branch_name or (f"agent/{_slug(ctx.title or task)[:40]}-{ctx.job_id[:6]}" if linked else None)
    session_id = f"coding-{ctx.job_id[:8]}-{uuid.uuid4().hex[:6]}"
    ctx.update_result({"session_id": session_id, "local_repo": name})
    await ctx.heartbeat(progress=f"Loading memory + agent (local repo {name})…")

    from agent.core import AgentCore
    from agent.tools import host_exec_allowed
    from memory.manager import create_memory_manager
    from models.provider import get_provider_for
    provider = get_provider_for("code")
    memory = create_memory_manager(project_id=ctx.project_id, session_id=session_id, provider=provider)
    agent = AgentCore(provider=provider, memory_manager=memory, project_id=ctx.project_id,
                      session_id=session_id, host_exec=host_exec_allowed("interactive"), local_code=True)

    r = f"repo='{name}'"
    state = ("It was just created and is empty." if created else
             f"It has {before['commits']} commit(s) and {before['files']} file(s); read the existing code "
             "before changing it.")
    steps = [
        f"git_sync_repo({r}" + (f", branch='{work_branch}'" if work_branch else "") + ").",
        f"Look around with run_command({r}, command='ls -la && git log --oneline -10') and read_file('{rel}<path>'). "
        "Don't guess at code you haven't read.",
        f"Write files with write_file('{rel}<path>'). Paths are relative to the repo ROOT: put index.html at "
        f"'{rel}index.html', not inside another '{name}/' folder.",
        f"TEST before committing with run_command({r}, ...): install dependencies and run the test suite if there "
        "is one; otherwise at least syntax-check every file you wrote (node --check file.js, python -m py_compile "
        "file.py) and check that every file a page or module references exists.",
        f"git_commit({r}, message=...) per logical change. Each commit is mirrored to the artifact folder "
        f"'{folder}' - that is what the user opens and downloads.",
    ]
    if linked:
        steps.append(f"git_push_pr({r}, title=..., body=...) to open a PR into {base_branch} on GitHub "
                     f"{linked['owner']}/{linked['repo']}.")
    else:
        steps.append("Do not try to push: this repo has no GitHub remote (the user can publish it later "
                     "from the Repository tab).")
    steps.append("Reply with a short summary: what you built, the files, how to run it, and the test outcome.")
    sys_extra = (
        f"You are a background coding agent. The code lives in local repo {name}, kept in Pantheon: a git "
        f"repository at workspace path '{rel}' (branch {before['branch']}). {state}"
        + (f" It is linked to GitHub {linked['owner']}/{linked['repo']}." if linked else "")
        + f"\nPass {r} to git_sync_repo, run_command, git_status, git_create_branch, git_merge, git_commit"
        + (" and git_push_pr" if linked else "") + ".\n\nPROCESS:\n"
        + "\n".join(f"  {i}. {t}" for i, t in enumerate(steps, 1)) + "\n"
    )
    if coding_context.strip():
        sys_extra += f"\nPROJECT CONTEXT:\n{coding_context}\n"

    await ctx.heartbeat(progress=f"Running coding agent loop in local repo {name}…")
    async with pinger_for(ctx, interval=30.0, max_quiet=AGENT_MAX_QUIET_SECONDS):
        result_text = await agent.run_autonomous(f"{sys_extra}\n\nTASK:\n{task}\n") or ""

    # Whatever the agent did, the work is kept: commit leftovers, mirror to artifacts.
    await ctx.heartbeat(progress="Saving the local repo…")
    notes = []
    try:
        if await lr.commit_all(d, f"Coding task {ctx.job_id[:8]}: changes left uncommitted"):
            notes.append("committed changes the agent left uncommitted")
        stats = await lr.sync_to_artifacts(ctx.project_id, name, edited_by=f"job:{ctx.job_id[:8]}")
        notes.append("mirrored to " + lr.mirror_summary(stats))
        after = await lr.info(ctx.project_id, name)
    except Exception as e:
        logger.exception("coding_task: saving local repo %s failed", name)
        notes.append(f"saving the repo failed: {e}")
        after = before
    if ctx.cancel_requested():
        return {"status": "cancelled", "session_id": session_id, "local_repo": name,
                "summary": (result_text or "")[:400], "notes": notes}

    pr_url = None
    if linked:
        m = re.search(r"https?://github\.com/[^\s)\]]+/pull/\d+", result_text or "")
        pr_url = m.group(0) if m else None
    new_commits = max(0, after.get("commits", 0) - before.get("commits", 0))

    artifact_id = None
    try:
        from artifacts.store import get_store, project_slug
        from artifacts import embedder
        proj = project_slug(ctx.project_id)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        body = (
            f"# Coding task: {ctx.title or _slug(task)}\n\n"
            f"_Job `{ctx.job_id[:8]}` on {today}_\n\n"
            f"**Local repo:** `{name}` (workspace `{rel}`) · **Branch:** `{after.get('branch')}` · "
            f"**Commits:** {new_commits} new, HEAD `{after.get('head', {}).get('sha')}`\n\n"
            f"**Files:** artifact folder `{folder}`"
            + (f" · **Linked:** `{linked['owner']}/{linked['repo']}`" if linked else "") + "\n\n"
            f"## Task\n\n{task}\n\n"
            + (f"## PR\n\n{pr_url}\n\n" if pr_url else "")
            + f"## Agent summary\n\n{result_text or '(no summary returned)'}\n\n"
            + "## Saved\n\n" + "\n".join(f"- {n}" for n in notes) + "\n"
        )
        a = get_store().create(
            project_id=ctx.project_id,
            path=f"{proj}/coding/{today}-{_slug(ctx.title or task)}.md",
            content=body, content_type="text/markdown",
            title=f"Coding: {ctx.title or _slug(task)}",
            tags=["coding-task", "local-repo"] + (["pr-opened"] if pr_url else []),
            source={"kind": "coding_task", "job_id": ctx.job_id, "local_repo": name,
                    "branch": after.get("branch"), "pr_url": pr_url},
            edited_by=f"job:{ctx.job_id[:8]}",
        )
        artifact_id = a["id"]
        embedder.schedule_embed(artifact_id, ctx.project_id, immediate=True)
    except Exception as e:
        logger.exception("coding_task: artifact save failed: %s", e)

    return {
        "status": "ok", "session_id": session_id, "local_repo": name, "artifact_folder": folder,
        "branch": after.get("branch"), "base_branch": base_branch, "commits": new_commits,
        "pr_url": pr_url, "artifact_id": artifact_id, "notes": notes,
        "summary": (result_text or "")[:1500],
    }
