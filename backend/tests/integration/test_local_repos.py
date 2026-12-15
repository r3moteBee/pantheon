"""Local code repositories (integrations/local_repos.py): git repos kept in
Pantheon at workspace repos/local/<name>/, mirrored into artifacts, usable by
the git_* tools / run_command / coding_task without a GitHub binding, and
publishable to GitHub with their history (remote_url is pointed at a local
bare repo; the GitHub API client is faked)."""
import os
import subprocess
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))

import pytest
from contextlib import ExitStack
from unittest.mock import patch

from agent.tools import execute_tool
from integrations import local_repos as lr


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def env(tmp_path):
    """Workspace + artifact store in tmp_path, no GitHub binding."""
    from artifacts.store import ArtifactStore
    ws = tmp_path / "ws"
    ws.mkdir()
    store = ArtifactStore(db_path=str(tmp_path / "artifacts.db"), blobs_dir=tmp_path / "blobs")
    with ExitStack() as st:
        st.enter_context(patch("agent.tools.workspace._get_workspace_base", return_value=ws))
        st.enter_context(patch("artifacts.store.get_store", return_value=store))
        st.enter_context(patch("artifacts.store.project_slug", side_effect=lambda p: p))
        st.enter_context(patch("artifacts.embedder.schedule_embed"))
        st.enter_context(patch("api.connections.get_project_repo_for_tools", return_value=None))
        yield {"ws": ws, "store": store, "tmp": tmp_path}


def _paths(store, project="test"):
    return sorted(store.paths(project))


# ── names ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", ["", "-x", "a/b", "../x", "x.git", "a b", "x" * 64, ".hidden"])
def test_bad_names_rejected(bad):
    with pytest.raises(lr.LocalRepoError):
        lr.validate_name(bad)


def test_suggest_name():
    assert lr.suggest_name("Maze Game Development") == "maze-game-development"
    assert lr.suggest_name("  ") == "code"


# ── create / list / mirror ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_creates_repo_on_main(env):
    d, created = await lr.ensure("test", "MazeGame")
    assert created and d == env["ws"] / "repos" / "local" / "MazeGame"
    assert _git(d, "branch", "--show-current") == "main"
    assert _git(d, "rev-list", "--count", "HEAD") == "1"
    assert (d / ".git" / "hooks" / "pre-commit").exists()
    assert lr.names("test") == ["MazeGame"]
    _, again = await lr.ensure("test", "MazeGame")
    assert again is False
    info = await lr.info("test", "MazeGame")
    assert info["linked"] is None and info["artifact_folder"] == "test/MazeGame/"


@pytest.mark.asyncio
async def test_ensure_refuses_non_repo_folder(env):
    (env["ws"] / "repos" / "local" / "Junk").mkdir(parents=True)
    (env["ws"] / "repos" / "local" / "Junk" / "f.txt").write_text("x")
    with pytest.raises(lr.LocalRepoError, match="not a git repository"):
        await lr.ensure("test", "Junk")


@pytest.mark.asyncio
async def test_sync_mirrors_head_and_removes_deleted_files(env):
    d, _ = await lr.ensure("test", "Game")
    (d / "index.html").write_text("<p>hi</p>")
    (d / "js").mkdir()
    (d / "js" / "game.js").write_text("let a = 1\n")
    (d / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff")
    await lr.commit_all(d, "first")
    stats = await lr.sync_to_artifacts("test", "Game")
    assert stats["created"] == 3
    assert _paths(env["store"]) == ["test/Game/index.html", "test/Game/js/game.js", "test/Game/logo.png"]
    a = env["store"].get_by_path("test", "test/Game/js/game.js")
    assert a["content"] == "let a = 1\n" and a["source"]["kind"] == "local_repo"

    again = await lr.sync_to_artifacts("test", "Game")
    assert again["unchanged"] == 3 and not again["created"] and not again["updated"]

    (d / "js" / "game.js").write_text("let a = 2\n")
    (d / "index.html").unlink()
    (d / "notcommitted.txt").write_text("draft")      # uncommitted files are not mirrored
    _git(d, "add", "js/game.js", "index.html")
    _git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "second")
    third = await lr.sync_to_artifacts("test", "Game")
    assert third["updated"] == 1 and third["removed"] == 1
    assert _paths(env["store"]) == ["test/Game/js/game.js", "test/Game/logo.png"]
    assert len(env["store"].list_versions(a["id"])) == 2


@pytest.mark.asyncio
async def test_sync_leaves_other_artifacts_in_the_folder_alone(env):
    d, _ = await lr.ensure("test", "Game")
    env["store"].create(project_id="test", path="test/Game/notes.md", content="mine", content_type="text/markdown")
    (d / "a.txt").write_text("a")
    await lr.commit_all(d, "a")
    await lr.sync_to_artifacts("test", "Game")
    assert "test/Game/notes.md" in _paths(env["store"])


# ── tools ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_git_tools_work_in_a_local_repo(env):
    res = await execute_tool("git_sync_repo", {"repo": "MazeGame"}, None, project_id="test", host_exec=True)
    assert "Created repo MazeGame" in res and "repos/local/MazeGame/" in res
    await execute_tool("write_file", {"path": "repos/local/MazeGame/game.js", "content": "x = 1\n"},
                       None, project_id="test", host_exec=True)
    # write_file doesn't mirror repos/ itself (the commit does, at the right path)
    assert _paths(env["store"]) == []
    st = await execute_tool("git_status", {"repo": "MazeGame"}, None, project_id="test", host_exec=True)
    assert "game.js" in st
    res = await execute_tool("git_commit", {"repo": "MazeGame", "message": "add game"}, None,
                             project_id="test", host_exec=True)
    assert "Committed successfully on branch 'main'" in res and "Mirrored to artifacts test/MazeGame/" in res
    assert _paths(env["store"]) == ["test/MazeGame/game.js"]
    out = await execute_tool("run_command", {"repo": "MazeGame", "command": "git log --oneline | wc -l"},
                             None, project_id="test", host_exec=True)
    assert "exit_code: 0" in out and "stdout:\n2" in out


@pytest.mark.asyncio
async def test_only_local_repo_is_the_default_without_a_binding(env):
    await lr.ensure("test", "Solo")
    res = await execute_tool("git_status", {}, None, project_id="test", host_exec=True)
    assert res == "Working tree clean."
    await lr.ensure("test", "Second")         # two repos: no guessing
    res = await execute_tool("git_status", {}, None, project_id="test", host_exec=True)
    assert "several repos (Second, Solo)" in res


@pytest.mark.asyncio
async def test_sync_without_binding_points_at_local_repos(env):
    res = await execute_tool("git_sync_repo", {}, None, project_id="test", host_exec=True)
    assert "has no repo yet" in res and "repo='<Name>'" in res


@pytest.mark.asyncio
async def test_tools_reject_bad_or_missing_local_repo(env):
    res = await execute_tool("git_status", {"repo": "../etc"}, None, project_id="test", host_exec=True)
    assert "Invalid local repo name" in res
    res = await execute_tool("git_commit", {"repo": "Nope", "message": "m"}, None, project_id="test", host_exec=True)
    assert "no local repo named 'Nope'" in res
    res = await execute_tool("run_command", {"repo": "Nope", "command": "pwd"}, None, project_id="test", host_exec=True)
    assert "no local repo named 'Nope'" in res


@pytest.mark.asyncio
async def test_push_pr_on_unlinked_repo_explains_and_mirrors(env):
    d, _ = await lr.ensure("test", "Game")
    (d / "a.txt").write_text("a")
    await lr.commit_all(d, "a")
    res = await execute_tool("git_push_pr", {"repo": "Game", "title": "t"}, None, project_id="test", host_exec=True)
    assert "not linked to GitHub" in res and "GitHub button" in res
    assert _paths(env["store"]) == ["test/Game/a.txt"]


# ── publish ─────────────────────────────────────────────────────────────────

class _FakeGitHub:
    prs = []

    def __init__(self, token):
        pass

    async def get_repo(self, owner, repo):
        return {"default_branch": "main"}

    async def create_pr(self, owner, repo, *, title, head, base, body=""):
        _FakeGitHub.prs.append({"head": head, "base": base, "title": title})
        return {"number": len(_FakeGitHub.prs), "html_url": f"https://github.com/{owner}/{repo}/pull/{len(_FakeGitHub.prs)}"}


@pytest.fixture
def remote(env):
    bare = env["tmp"] / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _FakeGitHub.prs = []
    with patch("integrations.local_repos.remote_url", return_value=str(bare)), \
         patch("integrations.github.GitHubClient", _FakeGitHub):
        yield bare


@pytest.mark.asyncio
async def test_publish_to_empty_repo_pushes_history_and_links(env, remote):
    d, _ = await lr.ensure("test", "Game")
    (d / "a.txt").write_text("a")
    await lr.commit_all(d, "a")
    res = await lr.publish("test", "Game", connection_id="c1", owner="octo", repo="game", token="tok")
    assert res["mode"] == "initial" and res["branch"] == "main" and res["pr_url"] is None
    assert _git(remote, "rev-list", "--count", "main") == "2"      # whole history
    linked = await lr.link(d)
    assert linked == {"owner": "octo", "repo": "game", "connection_id": "c1", "default_branch": "main"}
    assert "tok" not in (d / ".git" / "config").read_text()

    # Later work on the linked repo: branch + git_push_pr opens a PR there.
    with patch("api.connections.get_token", return_value="tok"), patch("api.connections.mark_used"):
        await execute_tool("git_create_branch", {"repo": "Game", "branch_name": "feat"}, None,
                           project_id="test", host_exec=True)
        (d / "b.txt").write_text("b")
        await execute_tool("git_commit", {"repo": "Game", "message": "b"}, None, project_id="test", host_exec=True)
        out = await execute_tool("git_push_pr", {"repo": "Game", "title": "Add b"}, None,
                                 project_id="test", host_exec=True)
    assert "created PR #1" in out
    assert _FakeGitHub.prs[-1] == {"head": "feat", "base": "main", "title": "Add b"}
    assert _git(remote, "rev-parse", "--verify", "feat")


@pytest.mark.asyncio
async def test_publish_again_to_same_repo_opens_a_pr(env, remote):
    d, _ = await lr.ensure("test", "Game")
    await lr.publish("test", "Game", connection_id="c1", owner="octo", repo="game", token="tok")
    (d / "c.txt").write_text("c")
    await lr.commit_all(d, "c")
    res = await lr.publish("test", "Game", connection_id="c1", owner="octo", repo="game", token="tok")
    assert res["mode"] == "branch" and res["branch"].startswith("pantheon/Game-") and res["pr_url"]
    assert _git(d, "branch", "--show-current") == "main"            # back where it was


@pytest.mark.asyncio
async def test_publish_to_repo_with_unrelated_history_merges_it(env, remote):
    other = env["tmp"] / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True, capture_output=True)
    (other / "README.md").write_text("# hello\n")
    _git(other, "add", ".")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "readme")
    _git(other, "push", "-q", "origin", "HEAD:main")
    d, _ = await lr.ensure("test", "Game")
    (d / "game.js").write_text("x")
    await lr.commit_all(d, "game")
    res = await lr.publish("test", "Game", connection_id="c1", owner="octo", repo="game", token="tok")
    assert res["mode"] == "merged-unrelated" and res["pr_url"]
    assert (d / "README.md").exists() and (d / "game.js").exists()


@pytest.mark.asyncio
async def test_publish_refuses_uncommitted_changes(env, remote):
    d, _ = await lr.ensure("test", "Game")
    (d / "draft.txt").write_text("x")
    with pytest.raises(lr.LocalRepoError, match="uncommitted"):
        await lr.publish("test", "Game", connection_id="c1", owner="octo", repo="game", token="tok")


# ── coding_task local mode ──────────────────────────────────────────────────

class _Ctx:
    def __init__(self, payload, title="Maze Game Development", project="test"):
        self.payload, self.title, self.description = payload, title, payload.get("task_description", "")
        self.job_id, self.project_id, self.result = "abcdef1234567890", project, {}
        self.last_progress = 0

    async def heartbeat(self, progress=None):
        pass

    def touch(self):
        pass

    def update_result(self, partial):
        self.result.update(partial)

    def cancel_requested(self):
        return False


@pytest.mark.asyncio
async def test_coding_task_without_binding_uses_a_local_repo(env):
    from jobs.handlers.coding_task import handle_coding_task
    seen = {}

    class _Agent:
        def __init__(self, **kw):
            seen["local_code"] = kw.get("local_code")

        async def run_autonomous(self, prompt):
            seen["prompt"] = prompt
            d = env["ws"] / "repos" / "local" / "maze-game-development"
            (d / "index.html").write_text("<canvas></canvas>")   # left uncommitted on purpose
            return "Built the maze."

    with patch("agent.core.AgentCore", _Agent), patch("models.provider.get_provider_for"), \
         patch("memory.manager.create_memory_manager"):
        res = await handle_coding_task(_Ctx({"task_description": "Build a maze game"}))
    assert res["status"] == "ok" and res["local_repo"] == "maze-game-development"
    assert seen["local_code"] is True and "repo='maze-game-development'" in seen["prompt"]
    assert "Do not try to push" in seen["prompt"]
    assert any("committed changes the agent left uncommitted" in n for n in res["notes"])
    paths = _paths(env["store"])
    assert "test/maze-game-development/index.html" in paths
    assert any(p.startswith("test/coding/") for p in paths)


@pytest.mark.asyncio
async def test_coding_task_named_local_repo_even_with_binding(env):
    from jobs.handlers.coding_task import handle_coding_task

    class _Agent:
        def __init__(self, **kw):
            pass

        async def run_autonomous(self, prompt):
            return "nothing to do"

    spec = {"connection_id": "c", "owner": "o", "repo": "r", "default_branch": "main"}
    with patch("api.connections.get_project_repo_for_tools", return_value=spec), \
         patch("agent.core.AgentCore", _Agent), patch("models.provider.get_provider_for"), \
         patch("memory.manager.create_memory_manager"):
        res = await handle_coding_task(_Ctx({"task_description": "x", "local_repo": "Tools"}))
    # Nothing committed: the reply alone is not delivered work (ported from Tuatha #418).
    assert res["status"] == "no_changes" and res["local_repo"] == "Tools" and res["commits"] == 0


@pytest.mark.asyncio
async def test_coding_task_cut_off_at_the_step_limit_is_incomplete(env):
    from jobs.handlers.coding_task import handle_coding_task

    class _Agent:
        def __init__(self, **kw):
            self.last_run = {}

        async def run_autonomous(self, prompt):
            d = env["ws"] / "repos" / "local" / "half-done"
            (d / "a.py").write_text("x = 1\n")
            self.last_run = {"iterations": 100, "truncated": True}
            return "Still working on it."

    with patch("agent.core.AgentCore", _Agent), patch("models.provider.get_provider_for"), \
         patch("memory.manager.create_memory_manager"):
        res = await handle_coding_task(_Ctx({"task_description": "x", "local_repo": "half-done"}))
    assert res["status"] == "incomplete" and res["truncated"] is True and res["commits"] >= 1
    assert any("step limit" in n for n in res["notes"])


# ── tool visibility ─────────────────────────────────────────────────────────

def test_has_local_repos(env):
    from agent.tools import has_local_repos
    assert has_local_repos("test") is False
    (env["ws"] / "repos" / "local" / "X" / ".git").mkdir(parents=True)
    assert has_local_repos("test") is True


# ── connect (clone) / pull / make a folder a repo ───────────────────────────

@pytest.mark.asyncio
async def test_clone_links_and_mirrors_then_pull_fast_forwards(env, remote):
    other = env["tmp"] / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True, capture_output=True)
    (other / "app.py").write_text("print(1)\n")
    _git(other, "add", ".")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "app")
    _git(other, "push", "-q", "origin", "HEAD:main")
    res = await lr.clone("test", "game", connection_id="c1", owner="octo", repo="game", token="tok")
    assert res["name"] == "game" and _paths(env["store"]) == ["test/game/app.py"]
    d = env["ws"] / "repos" / "local" / "game"
    assert lr.link_sync(d) == {"owner": "octo", "repo": "game", "connection_id": "c1", "default_branch": "main"}
    assert lr.linked_repos("test") == [("game", lr.link_sync(d))]
    assert (d / ".git" / "hooks" / "pre-commit").exists()

    (other / "app.py").write_text("print(2)\n")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "two")
    _git(other, "push", "-q", "origin", "HEAD:main")
    out = await lr.pull("test", "game", "tok")
    assert "up to date" in out["note"]
    assert env["store"].get_by_path("test", "test/game/app.py")["content"] == "print(2)\n"


@pytest.mark.asyncio
async def test_clone_of_empty_repo_gets_a_first_commit(env, remote):
    await lr.clone("test", "fresh", connection_id="c1", owner="octo", repo="fresh", token="tok")
    d = env["ws"] / "repos" / "local" / "fresh"
    assert _git(d, "branch", "--show-current") == "main" and _git(d, "rev-list", "--count", "HEAD") == "1"


@pytest.mark.asyncio
async def test_clone_refuses_existing_name(env, remote):
    await lr.ensure("test", "game")
    with pytest.raises(lr.LocalRepoError, match="already exists"):
        await lr.clone("test", "game", connection_id="c1", owner="octo", repo="game", token="tok")


@pytest.mark.asyncio
async def test_folder_becomes_a_repo_and_owns_its_files(env):
    st = env["store"]
    st.create(project_id="test", path="test/Notes/a.md", content="A", content_type="text/markdown")
    st.create(project_id="test", path="test/Notes/sub/b.txt", content="B", content_type="text/plain")
    res = await lr.from_folder("test", "Notes")
    assert res["files"] == 2
    d = env["ws"] / "repos" / "local" / "Notes"
    assert (d / "sub" / "b.txt").read_text() == "B" and _git(d, "rev-list", "--count", "HEAD") == "2"
    assert st.get_by_path("test", "test/Notes/a.md")["source"]["kind"] == "local_repo"
    (d / "a.md").unlink()
    await lr.commit_all(d, "drop a")
    await lr.sync_to_artifacts("test", "Notes")
    assert _paths(st) == ["test/Notes/sub/b.txt"]
    with pytest.raises(lr.LocalRepoError, match="already a repo"):
        await lr.from_folder("test", "Notes")
    with pytest.raises(lr.LocalRepoError, match="No artifacts"):
        await lr.from_folder("test", "Empty")


def test_linked_repo_folder_is_the_projects_github_repo(env, tmp_path):
    # env patches get_project_repo_for_tools; test the real one here.
    import api.connections as conns
    d = env["ws"] / "repos" / "local" / "site"
    d.mkdir(parents=True)
    _git(d, "init", "-q")
    _git(d, "config", "pantheon.remote", "octo/site")
    _git(d, "config", "pantheon.connection", "c9")
    _git(d, "config", "pantheon.defaultBranch", "trunk")
    with patch.object(conns, "get_project_binding", return_value=None):
        spec = conns._linked_spec("test")
        assert spec == {"connection_id": "c9", "owner": "octo", "repo": "site", "default_branch": "trunk",
                        "local_repo": "site"}
        e = env["ws"] / "repos" / "local" / "other"
        e.mkdir()
        _git(e, "init", "-q")
        _git(e, "config", "pantheon.remote", "octo/other")
        assert conns._linked_spec("test") is None            # two linked: no default


def test_clone_api_validates_names(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.local_repos as api_lr
    app = FastAPI()
    app.include_router(api_lr.router, prefix="/api")
    client = TestClient(app)
    with patch.object(api_lr, "_token_for", return_value="tok"):
        for owner, repo, name in [("..", "x", None), ("o", "..", None), ("o", "a/b", None), ("o", "r", "../x")]:
            r = client.post("/api/projects/test/local-repos/clone",
                            json={"connection_id": "c1", "owner": owner, "repo": repo, "name": name})
            assert r.status_code == 400, (owner, repo, name, r.text)


# ── migration of old project bindings ───────────────────────────────────────

def _bind(project, owner="octo", repo="game", branch="main"):
    from api.connections import _connect
    with _connect() as c:
        c.execute("DELETE FROM project_repo_bindings WHERE project_id = ?", (project,))
        c.execute("INSERT INTO project_repo_bindings (project_id, connection_id, owner, repo, default_branch, bound_at) "
                  "VALUES (?,?,?,?,?,?)", (project, "c1", owner, repo, branch, "2026-01-01"))


def _binding(project):
    from api.connections import get_project_binding
    return get_project_binding(project)


@pytest.mark.asyncio
async def test_migration_moves_an_existing_checkout(env):
    old = env["ws"] / "repos" / "octo__game"
    old.mkdir(parents=True)
    _git(old, "init", "-q", "-b", "main")
    (old / "x.py").write_text("x")
    _git(old, "add", ".")
    _git(old, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    _bind("migA")
    assert await lr.migrate_binding("migA") == "game"
    d = env["ws"] / "repos" / "local" / "game"
    assert not old.exists() and (d / "x.py").exists()
    assert lr.link_sync(d)["repo"] == "game" and _binding("migA") is None
    assert "test/game/x.py" not in _paths(env["store"])           # mirrored under migA's slug
    assert "migA/game/x.py" in _paths(env["store"], "migA")
    assert await lr.migrate_binding("migA") is None               # nothing left


@pytest.mark.asyncio
async def test_migration_clones_when_there_is_no_checkout(env, remote):
    _bind("migB", repo="game")
    with patch("api.connections.get_token", return_value="tok"):
        assert await lr.migrate_binding("migB") == "game"
    d = env["ws"] / "repos" / "local" / "game"
    assert lr.link_sync(d)["owner"] == "octo" and _binding("migB") is None


@pytest.mark.asyncio
async def test_failed_migration_keeps_the_binding(env):
    _bind("migC", repo="gone")
    with patch("api.connections.get_token", return_value="tok-secret"), \
         patch("integrations.local_repos.remote_url", return_value=str(env["tmp"] / "missing.git")):
        await lr.ensure_migrated("migC")                          # logs, never raises
        with pytest.raises(lr.LocalRepoError) as ei:
            await lr.migrate_binding("migC")
    assert "tok-secret" not in str(ei.value)
    assert _binding("migC") is not None
    assert not (env["ws"] / "repos" / "local" / "gone").exists()


@pytest.mark.asyncio
async def test_migration_picks_a_free_name(env, remote):
    await lr.ensure("migD", "game")                              # unrelated repo folder already named game
    _bind("migD", owner="octo", repo="game")
    with patch("api.connections.get_token", return_value="tok"):
        assert await lr.migrate_binding("migD") == "game-octo"
