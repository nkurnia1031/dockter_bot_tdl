"""Normalize permissions for shared workspace artifacts without loosening private roots."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from tme3bot.utility import is_protected_workspace_path

WORKSPACE_DIR_MODE = 0o777
WORKSPACE_FILE_MODE = 0o666


def _safe_chmod(path: Path, mode: int) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    if stat.S_IMODE(st.st_mode) == mode:
        return False
    try:
        os.chmod(path, mode)
    except OSError:
        return False
    return True


def ensure_workspace_permissions(
    target: Path | str,
    *,
    workspace_root: Path | str,
    recursive: bool = True,
) -> int:
    """Make workspace files and directories accessible across worker/FTP/host actions.

    Only paths strictly inside ``workspace_root`` (excluding protected system
    directories such as ``/workspace/tme3bot`` and never following symlinks) are
    modified. Private roots like ``/data`` and ``/database`` remain governed by
    the process ``0o077`` umask and explicit ``0o700``/``0o600`` modes.
    """
    if os.name != "posix":
        return 0
    try:
        root = Path(workspace_root).resolve(strict=True)
    except OSError:
        return 0
    candidate = Path(target)
    if candidate.is_symlink():
        return 0
    try:
        resolved = candidate.resolve(strict=True)
        relative = resolved.relative_to(root)
    except (OSError, ValueError):
        return 0
    if not relative.parts or is_protected_workspace_path(resolved, root):
        return 0

    updated = 0
    # Normalize intermediate parent directories inside workspace_root (excluding root itself).
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        if is_protected_workspace_path(current, root):
            return updated
        if current.is_dir() and _safe_chmod(current, WORKSPACE_DIR_MODE):
            updated += 1

    if resolved.is_file():
        if _safe_chmod(resolved, WORKSPACE_FILE_MODE):
            updated += 1
        return updated

    if not resolved.is_dir():
        return updated

    if _safe_chmod(resolved, WORKSPACE_DIR_MODE):
        updated += 1

    if not recursive:
        return updated

    for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
        base = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in dirnames:
            sub = base / dirname
            if sub.is_symlink() or is_protected_workspace_path(sub, root):
                continue
            kept_dirs.append(dirname)
            if _safe_chmod(sub, WORKSPACE_DIR_MODE):
                updated += 1
        dirnames[:] = kept_dirs
        for filename in filenames:
            item = base / filename
            if item.is_symlink():
                continue
            if _safe_chmod(item, WORKSPACE_FILE_MODE):
                updated += 1

    return updated
