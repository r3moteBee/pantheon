"""Path-safety helpers shared by the files API and agent tools."""
from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterator
from pathlib import Path


def is_within(target: Path, base: Path) -> bool:
    """True when resolved ``target`` is ``base`` or inside it.

    Use instead of ``str(target).startswith(str(base))``, which lets a sibling
    such as ``workspace_old/`` pass a check for ``workspace``.
    """
    try:
        return target.resolve().is_relative_to(base.resolve())
    except (OSError, ValueError):
        return False


def iter_files_within(root: Path, base: Path | None = None) -> Iterator[Path]:
    """Regular files under ``root``, recursively, for exporting/copying.

    Use instead of ``root.rglob("*")`` on workspace folders: rglob yields
    symlinked files (``x -> /etc/passwd``) whose content then leaves the
    workspace. Symlinks (files and directories) are skipped, and so is
    anything whose resolved path is not inside ``base`` (default ``root``).
    """
    base = base if base is not None else root
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        d = Path(dirpath)
        dirnames[:] = sorted(n for n in dirnames if not (d / n).is_symlink())
        for name in sorted(filenames):
            p = d / name
            if p.is_symlink() or not p.is_file() or not is_within(p, base):
                continue
            yield p


# Version-control metadata dirs. Never exported, imported or written through
# the file tools and API: a .git/config or hook runs commands on the next git
# call in that checkout (core.fsmonitor, core.hooksPath, hooks/*).
VCS_DIRS = frozenset({".git", ".hg", ".svn", ".bzr", "_darcs", ".jj"})


def is_vcs_path(relative: str) -> bool:
    """True when any component of ``relative`` is a VCS control dir/file
    (case-insensitive, either slash, and the spellings Windows and macOS
    treat as the same name: trailing dots/spaces, ``git~1``, ``.git::$DATA``,
    ignorable Unicode characters)."""
    for part in relative.replace("\\", "/").split("/"):
        name = "".join(c for c in part if unicodedata.category(c) != "Cf")
        name = name.split(":", 1)[0].rstrip(". ").lower()
        if name in VCS_DIRS or name == "git~1":
            return True
    return False


class VcsPathError(ValueError):
    """A write into version-control metadata."""


def check_not_vcs(target: Path, base: Path) -> Path:
    """Refuse to write ``target`` when it is VCS metadata under ``base``.
    Checked after resolving, so a symlink to .git doesn't help."""
    rel = target.resolve().relative_to(base.resolve())
    if is_vcs_path(rel.as_posix()):
        raise VcsPathError(f"Writing to version-control metadata is not allowed: {rel.as_posix()}. "
                           "Use the git tools to change a repository.")
    return target


class InvalidProjectId(ValueError):
    """A project id that would escape projects_dir. main.py maps it to 400."""


def check_project_id(project_id: str) -> str:
    """Reject project ids that would escape ``projects_dir`` when joined."""
    if (
        not project_id
        or project_id in (".", "..")
        or "/" in project_id
        or "\\" in project_id
        or "\x00" in project_id
    ):
        raise InvalidProjectId(f"Invalid project id: {project_id!r}")
    return project_id


def safe_filename(name: str, default: str = "download") -> str:
    """Reduce an untrusted filename (URL segment, Content-Disposition) to a
    bare basename with no directory components."""
    name = (name or "").replace("\\", "/").split("/")[-1].strip().strip("\x00")
    if name in ("", ".", ".."):
        return default
    return name
