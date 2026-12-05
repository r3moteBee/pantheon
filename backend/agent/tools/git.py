"""Local git tools (git_*) on the project's repo checkout (HOST_EXEC_TOOLS, gated)."""
from __future__ import annotations

from typing import Any
from agent.tools.registry import ToolContext, tool
from agent.tools import workspace as _ws


SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "git_sync_repo",
            "description": (
                "Clone/update the bound GitHub repo, or open/create local repo `repo` (repos/local/<repo>/). "
                "Run it first; pass the same `repo` to git_* and run_command."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "branch": {
                        "type": "string",
                        "description": "Branch to check out (created if missing)."
                    },
                    "fresh": {
                        "type": "boolean",
                        "description": "Delete and re-clone."
                    }
                },
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": "git status of the local checkout.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"}
                },
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_create_branch",
            "description": "Create or switch to a local branch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "branch_name": {
                        "type": "string"
                    }
                },
                "required": ["branch_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_merge",
            "description": (
                "Merge a branch into the current branch - the only correct way to merge. "
                "On conflicts it returns the hunks: edit only those, then git_commit. abort=true abandons the "
                "merge."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "branch": {
                        "type": "string",
                        "description": "Branch to merge in."
                    },
                    "message": {
                        "type": "string"
                    },
                    "abort": {
                        "type": "boolean"
                    }
                },
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_commit",
            "description": (
                "Stage and commit on the current branch; refuses unresolved conflict "
                "markers. Check the branch named in the result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "message": {
                        "type": "string"
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Paths to stage (default: all)."
                    }
                },
                "required": ["message"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "git_push_pr",
            "description": "Push the current branch and open a pull request.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "title": {
                        "type": "string"
                    },
                    "body": {
                        "type": "string"
                    },
                    "base": {
                        "type": "string",
                        "description": "Default: the repo's default branch."
                    }
                },
                "required": ["title"],
                "additionalProperties": False
            }
        }
    },
]


def _bad_branch(name: str) -> str | None:
    """Error text when ``name`` isn't a valid git branch name (also keeps
    '-'-prefixed names from being read as git options)."""
    from integrations.github import GitHubInvalidName, validate_ref_name
    try:
        validate_ref_name(name)
    except GitHubInvalidName as e:
        return str(e)
    return None


NEEDS_CHECKOUT = frozenset({"git_status", "git_create_branch", "git_merge", "git_commit", "git_push_pr"})


def _local_target(project: str, tool_args: dict[str, Any]) -> tuple[str | None, str | None]:
    """(local repo name, error) for this call: the `repo` argument, else - in a
    project with no GitHub repo bound - its only local repo. (None, None) means
    the bound GitHub checkout."""
    from integrations import local_repos as _lr
    name = (tool_args.get("repo") or "").strip()
    if name:
        try:
            return _lr.validate_name(name), None
        except _lr.LocalRepoError as e:
            return None, str(e)
    if _ws._resolve_repo_checkout(project) is not None:
        return None, None
    try:
        from api.connections import get_project_repo_for_tools
        if get_project_repo_for_tools(project):
            return None, None
    except Exception:
        return None, None
    local = _lr.names(project)
    return (local[0], None) if len(local) == 1 else (None, None)


def _local_hint(project: str) -> str:
    from integrations import local_repos as _lr
    local = _lr.names(project)
    have = (f" Local repos here: {', '.join(local)}." if local else "")
    return (" To keep code in Pantheon instead, call git_sync_repo with repo='<Name>' (creates a local repo "
            f"at repos/local/<Name>/, mirrored to artifacts).{have}")


@tool(prefix='git_')
async def _tool_git_tools(ctx: ToolContext, tool_name: str, tool_args: dict[str, Any]) -> Any:
    effective_project = ctx.effective_project
    local_name, err = _local_target(effective_project, tool_args)
    if err:
        return f"{tool_name}: {err}"
    if local_name:
        return await _local_git_tool(ctx, tool_name, tool_args, local_name)
    # Only ever the bound repo's checkout. Falling back to the workspace
    # root used to `git init` it, and git_commit / git_push_pr then added
    # and pushed the whole workspace (2026-10-22 review).
    cwd = _ws._resolve_repo_checkout(effective_project)
    if cwd is None and tool_name in NEEDS_CHECKOUT:
        return (f"{tool_name}: there is no local checkout of this project's repo yet. "
                "Run git_sync_repo first (it clones the bound GitHub repo into "
                "repos/<owner>__<repo>/, or with repo='<Name>' opens a local repo); git tools only work "
                "inside a checkout.")
    return await _git_tool_in(ctx, tool_name, tool_args, cwd)


async def _local_git_tool(ctx: ToolContext, tool_name: str, tool_args: dict[str, Any], name: str) -> Any:
    """git_* on a local repo (repos/local/<name>/)."""
    from integrations import local_repos as _lr
    project = ctx.effective_project
    try:
        if tool_name == "git_sync_repo":
            d, created = await _lr.ensure(project, name)
            notes = []
            linked = await _lr.link(d)
            if linked and linked.get("connection_id"):
                from api.connections import get_token
                token = get_token(linked["connection_id"])
                code, out, err = await _ws._run_git_cmd(
                    ["fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*"], d, env=_ws._git_auth_env(token))
                notes.append(f"Linked to GitHub {linked['owner']}/{linked['repo']}"
                             + ("" if code == 0 else f" (fetch failed: {(err or out)[:200]})") + ".")
            branch = (tool_args.get("branch") or "").strip()
            if branch:
                if (bad := _bad_branch(branch)):
                    return f"git_sync_repo: {bad}"
                code, _, _ = await _ws._run_git_cmd(["checkout", branch], d)
                if code != 0:
                    code, out, err = await _ws._run_git_cmd(["checkout", "-b", branch], d)
                    if code != 0:
                        return f"git_sync_repo: could not check out '{branch}': {err or out}"
            i = await _lr.info(project, name)
            rel = i["path"]
            return (f"{'Created' if created else 'Opened'} local repo {name} at workspace path '{rel}'.\n"
                    f"Branch: {i['branch']}\nHEAD: {i['head']['sha']} {i['head']['subject']}\n"
                    f"Write files with write_file('{rel}<path>') - at the repo root, not inside another "
                    f"'{name}/' folder. Pass repo='{name}' to run_command and the git_* tools. Each git_commit "
                    f"is mirrored to artifacts under {i['artifact_folder']}." + (" " + " ".join(notes) if notes else ""))
        d = _lr.repo_dir(project, name)
        if not (d / ".git").is_dir():
            return (f"{tool_name}: no local repo named {name!r} yet. Run git_sync_repo with repo='{name}' "
                    "first (it creates it).")
        if tool_name == "git_push_pr":
            return await _local_push_pr(ctx, tool_args, name, d)
        result = await _git_tool_in(ctx, tool_name, tool_args, d)
        if tool_name in ("git_commit", "git_merge") and isinstance(result, str) and (
                result.startswith("Committed successfully") or result.startswith("Merged")):
            try:
                stats = await _lr.sync_to_artifacts(project, name, edited_by=ctx.session_id or "agent")
                result += "\nMirrored to " + _lr.mirror_summary(stats) + "."
            except Exception as e:
                result += f"\n(Artifact mirror failed: {e})"
        return result
    except _lr.LocalRepoError as e:
        return f"{tool_name}: {e}"


async def _local_push_pr(ctx: ToolContext, tool_args: dict[str, Any], name: str, d) -> str:
    from integrations import local_repos as _lr
    linked = await _lr.link(d)
    stats = await _lr.sync_to_artifacts(ctx.effective_project, name, edited_by=ctx.session_id or "agent")
    if not linked:
        return (f"Local repo {name} is not linked to GitHub, so there is nothing to push to. The commits are "
                f"saved in Pantheon and mirrored to {_lr.mirror_summary(stats)}. If you worked on a branch, "
                "git_merge it into main. The user can publish the repo to GitHub from the chat's Repository tab.")
    from api.connections import get_token, mark_used
    from integrations.github import GitHubClient
    token = get_token(linked["connection_id"]) if linked.get("connection_id") else None
    if not token:
        return (f"Local repo {name} is linked to {linked['owner']}/{linked['repo']}, but that GitHub connection "
                "has no stored token. Re-add it on the Connections page (GitHub tab).")
    code, branch, err = await _ws._run_git_cmd(["branch", "--show-current"], d)
    branch = branch.strip()
    base = tool_args.get("base") or linked["default_branch"] or "main"
    if code != 0 or not branch:
        return f"Error getting current branch: {err or branch}"
    if branch == base:
        return (f"git_push_pr: you are on {base}, the PR's base. Create a branch with git_create_branch "
                f"(repo='{name}'), commit there, then git_push_pr.")
    url = _lr.remote_url(linked["owner"], linked["repo"])
    code, out, err = await _ws._run_git_cmd(["push", "-u", url, branch], d, env=_ws._git_auth_env(token))
    if code != 0:
        return f"Error pushing {branch}: {(err or out).replace(token, '********')}"
    try:
        pr = await GitHubClient(token).create_pr(linked["owner"], linked["repo"], title=tool_args["title"],
                                                 head=branch, base=base, body=tool_args.get("body") or "")
    except Exception as e:
        return f"Branch {branch} pushed, but creating the pull request failed: {e}"
    mark_used(linked["connection_id"])
    return (f"Successfully pushed branch {branch} and created PR #{pr.get('number')} in "
            f"{linked['owner']}/{linked['repo']}: {pr.get('html_url')}")


async def _git_tool_in(ctx: ToolContext, tool_name: str, tool_args: dict[str, Any], cwd) -> Any:
    effective_project = ctx.effective_project
    if tool_name == "git_sync_repo":
        import shutil
        from api.connections import get_project_repo_for_tools, get_token
        spec = get_project_repo_for_tools(effective_project)
        if not spec:
            return (f"No repo bound to project {effective_project}. Bind one "
                    f"on the Connections page (GitHub tab: add a token), then "
                    f"pick a repo in the chat's Repository tab." + _local_hint(effective_project))
        token = get_token(spec["connection_id"])  # None is fine for public repos
        owner, repo = spec["owner"], spec["repo"]
        branch = tool_args.get("branch") or spec["default_branch"] or "main"
        if (bad := _bad_branch(branch)):
            return f"git_sync_repo: {bad}"
        try:
            dest = _ws._repo_checkout_dir(effective_project, owner, repo)
        except ValueError as e:
            return f"git_sync_repo: {e}. Re-bind the repository on the Connections page."
        clean_url = f"https://github.com/{owner}/{repo}.git"
        auth_env = _ws._git_auth_env(token)

        def _redact(s: str) -> str:
            return s.replace(token, "********") if token else s

        if tool_args.get("fresh") and dest.exists():
            if dest.is_symlink() or not _ws.is_within(dest, _ws._get_workspace_base(effective_project) / "repos"):
                return f"git_sync_repo: refusing to delete {dest.name}: it is not inside the workspace's repos/ folder."
            shutil.rmtree(dest, ignore_errors=True)

        if (dest / ".git").exists():
            _ws._scrub_git_config(dest)
            # Update existing checkout: fetch all branches, then
            # check out + fast-forward the requested one.
            code, out, err = await _ws._run_git_cmd(
                ["fetch", clean_url,
                 "+refs/heads/*:refs/remotes/origin/*"],
                dest, auto_init=False, env=auth_env)
            if code != 0:
                return f"Fetch failed: {_redact(err or out)}"
            code, out, err = await _ws._run_git_cmd(
                ["checkout", branch], dest, auto_init=False)
            if code != 0:
                code, out, err = await _ws._run_git_cmd(
                    ["checkout", "-b", branch, f"origin/{branch}"],
                    dest, auto_init=False)
                if code != 0:
                    # Branch doesn't exist remotely either — create
                    # it locally from the current HEAD.
                    code, out, err = await _ws._run_git_cmd(
                        ["checkout", "-b", branch], dest, auto_init=False)
                    if code != 0:
                        return (f"Synced refs but could not check out "
                                f"'{branch}': {_redact(err or out)}")
            ff_code, _, ff_err = await _ws._run_git_cmd(
                ["merge", "--ff-only", f"origin/{branch}"],
                dest, auto_init=False)
            ff_note = ("" if ff_code == 0 else
                       "\nNote: could not fast-forward (local commits "
                       "or no matching remote branch) — working tree "
                       "left as-is.")
            _ws._install_precommit_hook(dest)  # refresh on every sync
            action = "Updated existing checkout"
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            code, out, err = await _ws._run_git_cmd(
                ["clone", clean_url, str(dest)],
                dest.parent, auto_init=False, env=auth_env)
            if code != 0:
                return f"Clone failed: {_redact(err or out)}"
            await _ws._run_git_cmd(["config", "user.email", "agent@pantheon.local"],
                               dest, auto_init=False)
            await _ws._run_git_cmd(["config", "user.name", "Pantheon Agent"],
                               dest, auto_init=False)
            _ws._install_precommit_hook(dest)
            code, out, err = await _ws._run_git_cmd(
                ["checkout", branch], dest, auto_init=False)
            if code != 0:
                await _ws._run_git_cmd(["checkout", "-b", branch],
                                   dest, auto_init=False)
            ff_note = ""
            action = "Cloned"

        _, head, _ = await _ws._run_git_cmd(["log", "-1", "--oneline"],
                                        dest, auto_init=False)
        rel = dest.relative_to(_ws._get_workspace_base(effective_project))
        return (f"{action} {owner}/{repo} at workspace path '{rel}/'.\n"
                f"Branch: {branch}\nHEAD: {head}\n"
                f"git_* tools and run_command now operate on this "
                f"checkout; read_file/write_file reach it via "
                f"'{rel}/<path>'.{ff_note}")

    elif tool_name == "git_status":
        code, stdout, stderr = await _ws._run_git_cmd(["status", "--porcelain"], cwd)
        if code != 0:
            return f"Git status error: {stderr or stdout}"
        return stdout if stdout else "Working tree clean."

    elif tool_name == "git_create_branch":
        branch_name = tool_args["branch_name"]
        if (bad := _bad_branch(branch_name)):
            return f"git_create_branch: {bad}"
        code, stdout, stderr = await _ws._run_git_cmd(["checkout", "-b", branch_name], cwd)
        if code != 0:
            # Switch to existing branch if branch already exists
            code, stdout, stderr = await _ws._run_git_cmd(["checkout", branch_name], cwd)
            if code != 0:
                return f"Error checking out branch {branch_name}: {stderr or stdout}"
            return f"Switched to existing branch {branch_name}"
        return f"Created and switched to branch {branch_name}"

    elif tool_name == "git_merge":
        if tool_args.get("abort"):
            code, stdout, stderr = await _ws._run_git_cmd(
                ["merge", "--abort"], cwd, auto_init=False)
            if code != 0:
                return f"Could not abort merge: {stderr or stdout}"
            return "Merge aborted — working tree restored."

        branch = (tool_args.get("branch") or "").strip()
        if not branch:
            return "git_merge: 'branch' is required (or pass abort=true)."
        if (bad := _bad_branch(branch)):
            return f"git_merge: {bad}"

        # Resolve the ref: as-given first, then origin/<branch>
        ref = branch
        code, _, _ = await _ws._run_git_cmd(
            ["rev-parse", "--verify", "--quiet", ref], cwd, auto_init=False)
        if code != 0:
            code, _, _ = await _ws._run_git_cmd(
                ["rev-parse", "--verify", "--quiet", f"origin/{branch}"],
                cwd, auto_init=False)
            if code != 0:
                return (f"git_merge: ref '{branch}' not found locally or as "
                        f"origin/{branch}. Run git_sync_repo first to fetch "
                        f"all remote branches.")
            ref = f"origin/{branch}"

        _, cur_branch, _ = await _ws._run_git_cmd(
            ["branch", "--show-current"], cwd, auto_init=False)
        cur_branch = cur_branch.strip() or "(detached HEAD)"
        msg = tool_args.get("message") or f"Merge {ref} into {cur_branch}"
        code, stdout, stderr = await _ws._run_git_cmd(
            ["merge", "--no-ff", "-m", msg, ref], cwd, auto_init=False)
        if code == 0:
            _, head, _ = await _ws._run_git_cmd(
                ["log", "-1", "--oneline"], cwd, auto_init=False)
            return f"Merged '{ref}' into '{cur_branch}'.\nHEAD: {head}"

        _, conflicted, _ = await _ws._run_git_cmd(
            ["diff", "--name-only", "--diff-filter=U"], cwd, auto_init=False)
        files = [f for f in conflicted.splitlines() if f.strip()]
        if not files:
            # Failed for a non-conflict reason (dirty tree, etc.) —
            # make sure no half-merge state lingers.
            await _ws._run_git_cmd(["merge", "--abort"], cwd, auto_init=False)
            return (f"Merge of '{ref}' failed (no conflicts): "
                    f"{stderr or stdout}\nAny partial merge was aborted.")

        sections = []
        for f in files[:10]:
            try:
                lines = (cwd / f).read_text(errors="replace").splitlines()
            except Exception:
                lines = []
            hunks, snippet, capture = [], [], False
            for i, ln in enumerate(lines, 1):
                if ln.startswith("<<<<<<< "):
                    capture, snippet = True, [f"  line {i}:"]
                if capture:
                    snippet.append("  " + ln)
                if capture and ln.startswith(">>>>>>> "):
                    capture = False
                    hunks.append("\n".join(snippet))
            joined = "\n".join(hunks[:5])
            if len(joined) > 4000:
                joined = joined[:4000] + "\n  …(truncated)"
            sections.append(f"--- {f} ---\n{joined or '  (markers not shown — read the file)'}")
        more = (f"\n(+{len(files) - 10} more conflicted files)"
                if len(files) > 10 else "")
        return (f"Merge of '{ref}' into '{cur_branch}' has CONFLICTS "
                f"in {len(files)} file(s):{more}\n\n"
                + "\n\n".join(sections)
                + "\n\nTO RESOLVE: edit ONLY the conflicted regions in "
                  "each file — choose or combine the code between the "
                  "<<<<<<< and >>>>>>> markers, delete the markers, and "
                  "leave the rest of the file untouched. Do NOT rewrite "
                  "whole files from memory. Validate with run_command "
                  "(compiler/tests), then git_commit to conclude the "
                  "merge. To bail out, call git_merge with abort=true.")

    elif tool_name == "git_commit":
        message = tool_args["message"]
        files = tool_args.get("files") or []
        if files:
            for f in files:
                code, stdout, stderr = await _ws._run_git_cmd(["add", f], cwd)
                if code != 0:
                    return f"Error staging file {f}: {stderr or stdout}"
        else:
            code, stdout, stderr = await _ws._run_git_cmd(["add", "."], cwd)
            if code != 0:
                return f"Error staging changes: {stderr or stdout}"

        # Refuse to commit unresolved conflict markers. ('=======' is
        # not matched alone — it false-positives on setext/reST
        # headings; the <<< / >>> lines are unambiguous.)
        code, hits, _ = await _ws._run_git_cmd(
            ["grep", "--cached", "-nE", "^(<{7}|>{7})( |$)"],
            cwd, auto_init=False)
        if code == 0 and hits.strip():
            return ("Refusing to commit: unresolved merge-conflict "
                    "markers are staged:\n" + hits[:1500] +
                    "\nResolve the conflicts first (keep the right "
                    "code, delete the <<<<<<</=======/>>>>>>> marker "
                    "lines), then git_commit again.")

        code, stdout, stderr = await _ws._run_git_cmd(["commit", "-m", message], cwd)
        if code != 0:
            return f"Error committing: {stderr or stdout}"
        _, cur_branch, _ = await _ws._run_git_cmd(
            ["branch", "--show-current"], cwd, auto_init=False)
        return (f"Committed successfully on branch "
                f"'{cur_branch.strip() or '(detached HEAD)'}': {stdout}")

    elif tool_name == "git_push_pr":
        from api.connections import (
            get_connection, get_token,
            get_project_repo_for_tools,
        )
        from integrations.github import GitHubClient
        spec = get_project_repo_for_tools(effective_project)
        if not spec:
            return (
                f"No repo bound to project {effective_project}. Bind one "
                f"on the Connections page (GitHub tab: add a token), then "
                f"pick a repo in the chat's Repository tab."
            )
        conn_row = get_connection(spec["connection_id"])
        if not conn_row:
            return "Connection not found. Re-add the GitHub token on the Connections page (GitHub tab)."
        token = get_token(conn_row["id"])
        if not token:
            return f"Connection {conn_row['id']} has no stored token. Re-add it on the Connections page (GitHub tab)."

        owner = spec["owner"]
        repo = spec["repo"]

        code, stdout, stderr = await _ws._run_git_cmd(["branch", "--show-current"], cwd)
        if code != 0 or not stdout.strip():
            return f"Error getting current branch: {stderr or stdout}"
        branch_name = stdout.strip()

        remote_url = f"https://github.com/{owner}/{repo}.git"
        _ws._scrub_git_config(cwd)
        code, stdout, stderr = await _ws._run_git_cmd(
            ["push", "-u", remote_url, branch_name], cwd, env=_ws._git_auth_env(token))
        if code != 0:
            safe_err = (stderr or stdout).replace(token, "********")
            return f"Error pushing to remote branch {branch_name}: {safe_err}"

        base_branch = tool_args.get("base") or conn_row.get("default_branch") or "main"
        client = GitHubClient(token)
        try:
            pr_res = await client.create_pr(
                owner,
                repo,
                title=tool_args["title"],
                head=branch_name,
                base=base_branch,
                body=tool_args.get("body") or "",
            )
            from api.connections import mark_used
            mark_used(conn_row["id"])
            return (
                f"Successfully pushed branch {branch_name} to remote and "
                f"created PR #{pr_res.get('number')} in {owner}/{repo}: "
                f"{pr_res.get('html_url')}"
            )
        except Exception as e:
            return (
                f"Branch {branch_name} pushed to remote successfully, but "
                f"failed to create Pull Request: {e}"
            )

    else:
        return f"Unknown git tool: {tool_name}"

