"""Environments for child processes that run code or files Pantheon doesn't trust.

The server's own environment holds the vault master key, API keys and bot
tokens. A child process inherits all of it unless told otherwise, so anything
that runs model-written code or parses a file from elsewhere gets one of these
instead. They are allowlists: a new setting stays out by default. Git has its
own (``utils.safe_git.git_env``).
"""
from __future__ import annotations

import os

# code_execute, run_command and the autoresearch benchmark.
_CODE_KEYS = frozenset({"PATH", "HOME", "USER", "LANG", "LC_ALL", "PYTHONPATH", "NODE_PATH", "TERM"})

# Document converters (pandoc, LibreOffice): also locale, temp and font settings,
# and what Windows needs to start a process.
_CONVERTER_KEYS = _CODE_KEYS | frozenset({
    "LOGNAME", "LANGUAGE", "TZ", "TMPDIR", "TMP", "TEMP", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH",
    "FONTCONFIG_PATH", "FONTCONFIG_FILE", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_DATA_DIRS", "XDG_RUNTIME_DIR", "SAL_USE_VCLPLUGIN",
    "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
})


def code_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """For model-written code and the commands that run it."""
    return {**{k: v for k, v in os.environ.items() if k in _CODE_KEYS}, **(extra or {})}


def converter_env() -> dict[str, str]:
    """For programs that parse documents."""
    return {k: v for k, v in os.environ.items() if k.upper() in _CONVERTER_KEYS or k.upper().startswith("LC_")}
