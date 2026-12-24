"""Run git on repositories whose ``.git/config`` may not be trustworthy.

Repo folders live in the workspace, which other software can write to (a file
share, a Nextcloud mount, code run by the agent). Git executes commands named
in a repository's own config (core.fsmonitor, filter.*.clean, core.sshCommand,
hooks, ...), so every git call Pantheon makes in a workspace repo goes through
here:

- ``git_env``     a minimal environment: no vault key, API keys or other
                  server settings for a child process to read;
- ``git_argv``    command-line overrides that switch off hooks, fsmonitor and
                  implicit bare repositories;
- ``repo_problem`` refuses a repository whose config sets anything outside a
                  list of settings known not to run commands or redirect
                  traffic. A list of the bad ones would miss the next one.

``run_command`` is not covered: it is gated by AGENT_HOST_EXEC and runs what
the user allowed.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TMP", "TEMP",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    # Windows needs these to start a process and find the user's profile.
    "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    # Git settings of the deployment itself (never of the repository).
    "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
})

_OVERRIDES = (
    "core.fsmonitor=false",
    f"core.hooksPath={os.devnull}",
    "safe.bareRepository=explicit",
    "protocol.ext.allow=never",
    "submodule.recurse=false",
    "diff.ignoreSubmodules=all",
)

# Settings a workspace repo may have, as lower-case "section.key" or
# "section.*.key" (with a subsection). Everything else is refused.
_ALLOWED = re.compile(r"""(?:
    core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks
            |autocrlf|safecrlf|eol|quotepath|longpaths|abbrev|compression|whitespace|commentchar
            |sharedrepository|trustctime|checkstat|untrackedcache)
  | extensions\.(?:objectformat|refstorage)
  | (?:user|author|committer)\.(?:name|email)
  | remote\.pushdefault
  | remote\..+\.(?:url|pushurl|fetch|push|prune|prunetags|tagopt|mirror|skipfetchall|skipdefaultupdate|gh-resolved)
  | branch\.(?:autosetupmerge|autosetuprebase|sort)
  | branch\..+\.(?:remote|merge|rebase|pushremote|description|vscode-merge-base|gh-merge-base)
  | pull\.(?:rebase|ff)
  | push\.(?:default|autosetupremote|followtags)
  | fetch\.(?:prune|prunetags|parallel)
  | merge\.(?:conflictstyle|ff|renames|renamelimit|log|stat)
  | diff\.(?:algorithm|renames|renamelimit|context|colormoved|mnemonicprefix|noprefix)
  | init\.defaultbranch
  | rebase\.(?:autostash|autosquash)
  | rerere\.(?:enabled|autoupdate)
  | gc\.auto
  | submodule\.active
  | submodule\..+\.(?:url|active|branch)
  | color\.[a-z.]+
  | advice\.[a-z]+
  | lfs\.repositoryformatversion
  | pantheon\.(?:remote|connection|defaultbranch)
)""", re.VERBOSE | re.IGNORECASE | re.DOTALL)


class UnsafeRepoError(RuntimeError):
    """The repository's own config could run commands or redirect traffic."""


def git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEYS or k.upper().startswith("LC_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra or {})
    return env


def _subcommand(args: list[str]) -> int | None:
    """Index of the git subcommand in ``args`` (after leading ``-c k=v`` pairs)."""
    i = 0
    while i < len(args) and args[i] == "-c":
        i += 2
    return i if i < len(args) else None


def git_argv(args: list[str]) -> list[str]:
    argv = ["git"]
    for o in _OVERRIDES:
        argv += ["-c", o]
    # .gitmodules can override diff.ignoreSubmodules, but not the option. git
    # status would otherwise run inside each submodule, under its config.
    sub = _subcommand(args)
    if sub is not None and args[sub] in ("status", "diff"):
        args = [*args[:sub + 1], "--ignore-submodules=all", *args[sub + 1:]]
    return argv + list(args)


def repo_problem(cwd: Path | str, *, nested: bool = False) -> str | None:
    """Why git must not run in ``cwd``, or None. Reading config runs nothing.
    ``nested``: a repository inside another one (git itself sets core.worktree
    in a submodule)."""
    env = git_env({"LC_ALL": "C", "LANGUAGE": "C"})
    try:
        res = subprocess.run(
            git_argv(["config", "--local", "--no-includes", "--list", "--name-only", "-z"]),
            cwd=str(cwd), env=env, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not check the repository's git config: {e}"
    if res.returncode != 0:
        err = res.stderr.decode(errors="replace").strip()
        if "can only be used inside a git repository" in err:
            return None                          # no repository here (git init / clone)
        return f"could not check the repository's git config: {err[:300]}"
    keys = [k for k in res.stdout.decode(errors="replace").split("\0") if k]
    bad = sorted({k for k in keys if not _ALLOWED.fullmatch(k) and not (nested and k == "core.worktree")})
    if not bad:
        return None
    shown = ", ".join(repr(k)[1:-1][:80] for k in bad[:5]) + (f" and {len(bad) - 5} more" if len(bad) > 5 else "")
    return (f"refusing to run git here: the repository's .git/config sets {shown}, which Pantheon does not allow "
            "because such settings can run commands. If you added it yourself, remove it with "
            "`git config --local --unset-all <name>`; if you did not, treat the folder as tampered with.")


def problem_for(args: list[str], cwd: Path | str) -> str | None:
    """repo_problem for running ``git *args`` in ``cwd``. ``git add`` also runs
    git inside every repository nested in the tree, whatever the submodule
    settings say, so it needs those checked too."""
    problem = repo_problem(cwd)
    sub = _subcommand(args)
    if problem or sub is None or args[sub] != "add":
        return problem
    root = str(cwd)
    for d, dirs, files in os.walk(root, followlinks=False):
        if d != root and (".git" in dirs or ".git" in files or os.path.islink(os.path.join(d, ".git"))):
            problem = repo_problem(d, nested=True)
            if problem:
                return f"nested repository {os.path.relpath(d, root)}: {problem}"
        dirs[:] = [n for n in dirs if n != ".git"]
    return None


def check_repo(args: list[str], cwd: Path | str) -> None:
    problem = problem_for(args, cwd)
    if problem:
        raise UnsafeRepoError(problem)


def run_git(args: list[str], cwd: Path | str, *, timeout: float = 60, text: bool = False,
            check: bool = False) -> subprocess.CompletedProcess:
    """Synchronous git in a workspace repo. Raises UnsafeRepoError."""
    check_repo(args, cwd)
    return subprocess.run(git_argv(args), cwd=str(cwd), env=git_env(), capture_output=True,
                          text=text, timeout=timeout, check=check)
