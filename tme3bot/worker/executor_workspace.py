from __future__ import annotations

import shutil
from pathlib import (
    Path,
)
from typing import (
    Any,
)

from tme3bot.utility import PROTECTED_WORKSPACE_DIRS, is_protected_workspace_path


class WorkspaceExecutorMixin:

    def _workspace_path(self, raw: str, *, require_absolute: bool = False) -> Path:
        root = Path(self.config.utility_workspace_root).resolve()
        path = Path(raw)
        if require_absolute and not path.is_absolute():
            raise ValueError("Path utility harus absolut dan berasal dari pilihan workspace.")
        if not path.is_absolute():
            path = root / path
        resolved = path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ValueError("Path harus berada di dalam workspace.") from exc
        if is_protected_workspace_path(resolved, root):
            raise ValueError("Folder sistem /workspace/tme3bot tidak dapat diakses dari workspace.")
        return resolved

    def workspace_disk(self) -> dict[str, Any]:
        """Return total, used, and free bytes on the workspace filesystem."""
        root = Path(self.config.utility_workspace_root).resolve()
        usage = shutil.disk_usage(root)
        total = max(0, int(usage.total))
        used = max(0, int(usage.used))
        free = max(0, int(usage.free))
        used_percent = round((used / total) * 100.0, 1) if total > 0 else 0.0
        return {
            "path": "/workspace",
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "used_percent": used_percent,
        }

    def workspace_tree(self, raw: str = "/workspace") -> dict[str, Any]:
        """Return a safe, shallow directory listing for the active workspace."""
        root = Path(self.config.utility_workspace_root).resolve()
        current = self._workspace_path(raw or str(root))
        if not current.is_dir():
            raise ValueError("Folder workspace tidak ditemukan.")
        relative = current.relative_to(root)
        display_path = "/workspace" if not relative.parts else "/workspace/" + "/".join(relative.parts)
        items: list[dict[str, Any]] = []
        for entry in sorted(current.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
            if entry.is_symlink():
                continue
            if not relative.parts and entry.name in PROTECTED_WORKSPACE_DIRS:
                continue
            item_path = display_path.rstrip("/") + "/" + entry.name
            if entry.is_dir():
                try:
                    children = list(entry.iterdir())
                    files = sum(1 for child in children if child.is_file())
                    directories = sum(1 for child in children if child.is_dir())
                except OSError:
                    files, directories = 0, 0
                items.append({
                    "name": entry.name,
                    "path": item_path,
                    "kind": "directory",
                    "files": files,
                    "directories": directories,
                    "has_children": bool(files or directories),
                })
            elif entry.is_file():
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = None
                items.append({"name": entry.name, "path": item_path, "kind": "file", "size": size})
        return {"path": display_path, "items": items}
