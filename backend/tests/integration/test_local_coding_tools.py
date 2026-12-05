"""Tests for the local coding loop tools: git_sync_repo + run_command.

(Repo folders themselves, incl. GitHub clone and binding migration, are in test_local_repos.py.)

git_sync_repo network calls are mocked at the _run_git_cmd layer (same
convention as test_git_tools.py); run_command executes for real through
the subprocess sandbox.
"""
import os

os.environ.setdefault("DATA_DIR", "/tmp/pantheon-tests-data")

import pytest
from unittest.mock import patch, AsyncMock

from agent.tools import execute_tool, _repo_checkout_dir


# ── run_command ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
@patch("agent.tools.workspace._resolve_repo_checkout", return_value=None)
@patch("agent.tools.workspace._get_workspace_base")
async def test_run_command_executes_in_workspace(mock_base, _mock_checkout, tmp_path):
    mock_base.return_value = tmp_path
    res = await execute_tool(
        "run_command", {"command": "echo hello && pwd"}, None, project_id="test", host_exec=True)
    assert "exit_code: 0" in res
    assert "hello" in res
    assert str(tmp_path) in res  # ran with cwd inside the workspace


@pytest.mark.asyncio
@patch("agent.tools.workspace._resolve_repo_checkout")
@patch("agent.tools.workspace._get_workspace_base")
async def test_run_command_prefers_repo_checkout(mock_base, mock_checkout, tmp_path):
    checkout = tmp_path / "repos" / "o__r"
    checkout.mkdir(parents=True)
    mock_base.return_value = tmp_path
    mock_checkout.return_value = checkout
    res = await execute_tool("run_command", {"command": "pwd"}, None, project_id="test", host_exec=True)
    assert "exit_code: 0" in res
    assert str(checkout) in res


@pytest.mark.asyncio
@patch("agent.tools.workspace._resolve_repo_checkout", return_value=None)
@patch("agent.tools.workspace._get_workspace_base")
async def test_run_command_workdir_traversal_blocked(mock_base, _mock_checkout, tmp_path):
    base = tmp_path / "ws"
    base.mkdir()
    mock_base.return_value = base
    res = await execute_tool(
        "run_command", {"command": "pwd", "workdir": "../"}, None, project_id="test", host_exec=True)
    assert "escapes the workspace" in res


@pytest.mark.asyncio
@patch("agent.tools.workspace._resolve_repo_checkout", return_value=None)
@patch("agent.tools.workspace._get_workspace_base")
async def test_run_command_missing_workdir(mock_base, _mock_checkout, tmp_path):
    mock_base.return_value = tmp_path
    res = await execute_tool(
        "run_command", {"command": "pwd", "workdir": "nope"}, None, project_id="test", host_exec=True)
    assert "workdir not found" in res


@pytest.mark.asyncio
async def test_run_command_empty():
    res = await execute_tool("run_command", {"command": "  "}, None, project_id="test", host_exec=True)
    assert "empty command" in res


@pytest.mark.asyncio
@patch("agent.tools.workspace._resolve_repo_checkout", return_value=None)
@patch("agent.tools.workspace._get_workspace_base")
async def test_run_command_timeout(mock_base, _mock_checkout, tmp_path):
    mock_base.return_value = tmp_path
    res = await execute_tool(
        "run_command",
        {"command": "sleep 5", "timeout_seconds": 1},
        None, project_id="test", host_exec=True)
    assert "timed_out: true" in res


# ── git_sync_repo ───────────────────────────────────────────────────────────

_SPEC = {"connection_id": "c1", "owner": "octo", "repo": "demo",
         "default_branch": "main"}


@pytest.mark.asyncio
@patch("api.connections.get_project_repo_for_tools", return_value=None)
@patch("agent.tools.workspace._get_workspace_base")
async def test_git_sync_repo_without_repo_explains(mock_base, _mock_spec, tmp_path):
    # GitHub repos are repo folders now (clone/migration: test_local_repos.py).
    mock_base.return_value = tmp_path
    res = await execute_tool("git_sync_repo", {}, None, project_id="test", host_exec=True)
    assert "has no repo yet" in res and "repo='<Name>'" in res and "Connect GitHub repo" in res


# ── checkout resolution shared by git_* tools ───────────────────────────────

def test_repo_checkout_dir_layout(tmp_path):
    with patch("agent.tools.workspace._get_workspace_base", return_value=tmp_path):
        d = _repo_checkout_dir("p1", "octo", "demo")
    assert d == tmp_path / "repos" / "octo__demo"


@pytest.mark.asyncio
@patch("api.connections.get_project_repo_for_tools", return_value=_SPEC)
@patch("agent.tools.workspace._run_git_cmd", new_callable=AsyncMock)
@patch("agent.tools.workspace._get_workspace_base")
async def test_git_status_uses_checkout_when_present(mock_base, mock_run, _mock_spec, tmp_path):
    mock_base.return_value = tmp_path
    dest = tmp_path / "repos" / "octo__demo"
    (dest / ".git").mkdir(parents=True)
    mock_run.return_value = (0, "M  app.py", "")

    res = await execute_tool("git_status", {}, None, project_id="test", host_exec=True)
    assert res == "M  app.py"
    mock_run.assert_called_once_with(["status", "--porcelain"], dest)
