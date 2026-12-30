"""Worker-side execution engine for cross-endpoint Storage Transfers (Copy & Move).

Supports all combinations of:
- Cloud remotes (via rclone/bclone adapter)
- Worker Workspace filesystem (pinned to owning worker)
- Telegram Storage catalog (via TDL adapter + private per-job staging)

All external I/O (rclone, TDL/Telegram catalog, disk usage) goes through small
adapter protocols so the engine can be thoroughly tested without live
credentials or production services.
"""

from __future__ import annotations

import posixpath
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from tme3bot.workspace_permissions import ensure_workspace_permissions, Protocol

from tme3bot.application.storage_transfer import (
    TRANSFER_STAGING_DIRNAME,
    collision_free_filename,
    normalize_relative_path,
)
from tme3bot.storage_preflight import (
    InventoryItem,
    InventorySnapshot,
    PreflightDecision,
    exact_workspace_target_check,
    plan_inventory_preflight,
    scan_workspace_inventory,
)
from tme3bot.utility import is_protected_workspace_path


DEFAULT_MIN_FREE_BYTES = 64 * 1024 * 1024  # 64 MiB safety margin


class RcloneTransferAdapter(Protocol):
    """Minimal rclone/bclone adapter for cross-endpoint Storage Transfer."""

    def list_files(
        self,
        remote: str,
        path: str,
        *,
        recursive: bool = True,
        allow_missing: bool = False,
    ) -> list[dict[str, Any]]:
        """List files under remote:path. Each entry has {path, name, size, is_dir}."""

    def stat_file(self, remote: str, path: str) -> dict[str, Any] | None:
        """Return {path, name, size} if file exists, None if confirmed absent.
        Raise an exception if existence cannot be proven (ambiguous)."""

    def copy_server_side(
        self,
        src_remote: str,
        src_path: str,
        dst_remote: str,
        dst_path: str,
        *,
        across_configs: bool = False,
    ) -> None:
        """Attempt provider-side copy (never move) between rclone remotes."""

    def copy_relay(
        self,
        src_remote: str,
        src_path: str,
        dst_remote: str,
        dst_path: str,
    ) -> None:
        """Copy between rclone remotes by streaming through this worker."""

    def download_to_local(self, remote: str, remote_path: str, local_path: Path) -> None:
        """Download a single remote file to local_path."""

    def upload_from_local(self, local_path: Path, remote: str, remote_path: str) -> None:
        """Upload a single local file to remote:remote_path."""

    def delete_file(self, remote: str, remote_path: str) -> None:
        """Delete a single file on the remote."""


class TelegramTransferAdapter(Protocol):
    """Minimal TDL + Storage catalog adapter for Telegram Storage transfers."""

    def list_folder_items(
        self,
        *,
        folder_id: int | None = None,
        folder_path: str = "",
        recursive: bool = True,
    ) -> list[dict[str, Any]]:
        """List Telegram Storage catalog items in a folder."""

    def find_existing_item(self, *, folder_path: str, display_name: str) -> dict[str, Any] | None:
        """Return existing catalog item {item_id, display_name, size, folder_path} or None."""

    def download_item(self, item: dict[str, Any], local_path: Path) -> None:
        """Download Telegram Storage item via TDL to local_path."""

    def upload_item(
        self,
        local_path: Path,
        *,
        folder_id: int | None,
        folder_path: str,
        display_name: str,
        keywords: str = "",
    ) -> dict[str, Any]:
        """Upload local_path to Telegram Storage via TDL and register in catalog."""

    def delete_item(self, item: dict[str, Any]) -> None:
        """Delete Telegram Storage message & catalog entry."""


@dataclass
class _ExpandedFile:
    source_key: str
    source_kind: str
    source_path: str  # remote relative path, workspace abs path, or telegram rel path
    relative_path: str  # relative path within selected root to preserve folder structure
    name: str
    size: int
    metadata: dict[str, Any]
    workspace_identity: dict[str, int] | None = None


def _join_rel(base: str, rel: str) -> str:
    clean_base = normalize_relative_path(base)
    clean_rel = normalize_relative_path(rel)
    if clean_base and clean_rel:
        return f"{clean_base}/{clean_rel}"
    return clean_base or clean_rel


def _split_dir_name(rel_path: str) -> tuple[str, str]:
    clean = normalize_relative_path(rel_path)
    if "/" not in clean:
        return "", clean
    parent, name = clean.rsplit("/", 1)
    return parent, name


def _safe_workspace_resolve(workspace_root: Path, raw_path: str) -> Path:
    root = workspace_root.resolve()
    text = str(raw_path or "").strip()
    if text == "/workspace":
        candidate = root
    elif text.startswith("/workspace/"):
        candidate = root / text[len("/workspace/"):]
    else:
        p = Path(text)
        candidate = p if p.is_absolute() else (root / p)
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path di luar Workspace: {raw_path}") from exc
    if is_protected_workspace_path(resolved, root):
        raise ValueError(f"Path sistem Workspace tidak dapat diakses: {raw_path}")
    return resolved


def _fmt_bytes(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(size)} B"


class StorageTransferExecutor:
    """Executes one ``storage_transfer`` job across cloud, Workspace, and Telegram endpoints."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        rclone: RcloneTransferAdapter | None = None,
        telegram: TelegramTransferAdapter | None = None,
        disk_usage_fn: Callable[[Path], Any] | None = None,
        min_free_bytes: int = DEFAULT_MIN_FREE_BYTES,
        emit_progress: Callable[[dict[str, Any]], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        log_fn: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.rclone = rclone
        self.telegram = telegram
        self.disk_usage_fn = disk_usage_fn or shutil.disk_usage
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.emit_progress = emit_progress
        self.is_cancelled = is_cancelled or (lambda: False)
        self.log_fn = log_fn
        self._staging_meta_lock = threading.Lock()
        self._staging_locks: dict[str, threading.Lock] = {}

    @staticmethod
    def _destination_service_key(route: dict[str, Any]) -> str:
        dest = route.get("destination") or {}
        kind = str(dest.get("kind") or "").strip().lower()
        if kind == "rclone":
            remote = str(dest.get("remote") or "").strip().lower()
            return f"rclone:{remote}" if remote else f"rclone:{route.get('destination_id') or ''}"
        if kind in {"telegram", "workspace"}:
            return kind
        return f"{kind}:{route.get('destination_id') or ''}"

    def _staging_lock_for(self, source_key: str) -> threading.Lock:
        with self._staging_meta_lock:
            lock = self._staging_locks.get(source_key)
            if lock is None:
                lock = threading.Lock()
                self._staging_locks[source_key] = lock
            return lock

    def _log(self, message: str) -> None:
        if callable(self.log_fn):
            try:
                self.log_fn(message)
            except Exception:
                pass

    def _staging_dir(self, job_id: str) -> Path:
        safe_id = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in str(job_id or "job"))
        return self.workspace_root / TRANSFER_STAGING_DIRNAME / safe_id

    def _check_disk_space(self, required_bytes: int) -> None:
        usage = self.disk_usage_fn(self.workspace_root)
        free = int(getattr(usage, "free", 0))
        needed = max(0, int(required_bytes)) + self.min_free_bytes
        if free < needed:
            raise RuntimeError(
                f"INSUFFICIENT_WORKER_DISK: ruang disk Workspace tidak cukup "
                f"(tersedia {free} byte, butuh minimal {needed} byte)."
            )

    def _expand_sources(self, payload: dict[str, Any]) -> list[_ExpandedFile]:
        source = payload["source"]
        items = payload["items"]
        kind = source["kind"]
        completed_cleanups = set(payload.get("completed_cleanup_keys") or [])
        expected_ws_identities = payload.get("expected_workspace_identities") or {}
        expanded: list[_ExpandedFile] = []

        if kind == "rclone":
            if self.rclone is None:
                raise RuntimeError("Adapter rclone tidak tersedia pada worker.")
            remote = source["remote"]
            for item in items:
                src_path = normalize_relative_path(item["path"])
                if item.get("is_dir"):
                    base_name = item.get("name") or posixpath.basename(src_path)
                    listed = self.rclone.list_files(remote, src_path, recursive=True)
                    for entry in listed:
                        if entry.get("is_dir"):
                            continue
                        raw_entry_path = normalize_relative_path(entry["path"])
                        if raw_entry_path == src_path or raw_entry_path.startswith(src_path + "/"):
                            full_remote_path = raw_entry_path
                            sub = raw_entry_path[len(src_path) + 1:] if raw_entry_path.startswith(src_path + "/") else posixpath.basename(raw_entry_path)
                        else:
                            full_remote_path = _join_rel(src_path, raw_entry_path)
                            sub = raw_entry_path
                        rel = f"{base_name}/{sub}" if sub else base_name
                        src_key = f"rclone:{remote}:{full_remote_path}"
                        if src_key in completed_cleanups:
                            continue
                        expanded.append(
                            _ExpandedFile(
                                source_key=src_key,
                                source_kind="rclone",
                                source_path=full_remote_path,
                                relative_path=normalize_relative_path(rel),
                                name=posixpath.basename(rel),
                                size=int(entry.get("size") or 0),
                                metadata={"remote": remote},
                            )
                        )
                else:
                    src_key = f"rclone:{remote}:{src_path}"
                    if src_key in completed_cleanups:
                        continue
                    name = item.get("name") or posixpath.basename(src_path)
                    stat = None
                    try:
                        stat = self.rclone.stat_file(remote, src_path)
                    except Exception:
                        stat = None
                    size = int((stat or {}).get("size") if stat and stat.get("size") is not None else item.get("size") or 0)
                    expanded.append(
                        _ExpandedFile(
                            source_key=src_key,
                            source_kind="rclone",
                            source_path=src_path,
                            relative_path=normalize_relative_path(name),
                            name=name,
                            size=size,
                            metadata={"remote": remote},
                        )
                    )
            return expanded

        if kind == "workspace":
            for item in items:
                resolved = _safe_workspace_resolve(self.workspace_root, item["path"])
                rel_key_prefix = f"workspace:{resolved.relative_to(self.workspace_root).as_posix()}"
                if not resolved.exists():
                    if rel_key_prefix in completed_cleanups:
                        continue
                    raise FileNotFoundError(f"Sumber Workspace tidak ditemukan: {item['path']}")
                if resolved.is_dir():
                    base_name = resolved.name
                    for child in sorted(resolved.rglob("*")):
                        if child.is_symlink() or not child.is_file():
                            continue
                        src_key = f"workspace:{child.relative_to(self.workspace_root).as_posix()}"
                        if src_key in completed_cleanups:
                            continue
                        rel_inside = child.relative_to(resolved).as_posix()
                        rel = normalize_relative_path(f"{base_name}/{rel_inside}")
                        st = child.stat()
                        identity = expected_ws_identities.get(src_key) or {
                            "size": int(st.st_size),
                            "mtime_ns": int(st.st_mtime_ns),
                            "ino": int(st.st_ino),
                        }
                        expanded.append(
                            _ExpandedFile(
                                source_key=src_key,
                                source_kind="workspace",
                                source_path=str(child),
                                relative_path=rel,
                                name=child.name,
                                size=int(st.st_size),
                                metadata={"workspace_path": item["path"]},
                                workspace_identity=identity,
                            )
                        )
                else:
                    if rel_key_prefix in completed_cleanups:
                        continue
                    st = resolved.stat()
                    identity = expected_ws_identities.get(rel_key_prefix) or {
                        "size": int(st.st_size),
                        "mtime_ns": int(st.st_mtime_ns),
                        "ino": int(st.st_ino),
                    }
                    expanded.append(
                        _ExpandedFile(
                            source_key=rel_key_prefix,
                            source_kind="workspace",
                            source_path=str(resolved),
                            relative_path=normalize_relative_path(resolved.name),
                            name=resolved.name,
                            size=int(st.st_size),
                            metadata={"workspace_path": item["path"]},
                            workspace_identity=identity,
                        )
                    )
            return expanded

        if kind == "telegram":
            if self.telegram is None:
                raise RuntimeError("Adapter Telegram Storage (TDL) tidak tersedia pada worker.")
            for item in items:
                if item.get("is_dir"):
                    base_folder_path = normalize_relative_path(item.get("folder_path"))
                    base_name = item.get("name") or posixpath.basename(base_folder_path) or "telegram"
                    listed = self.telegram.list_folder_items(
                        folder_id=item.get("folder_id"),
                        folder_path=base_folder_path,
                        recursive=True,
                    )
                    for entry in listed:
                        entry_folder = normalize_relative_path(entry.get("folder_path"))
                        display_name = str(entry.get("display_name") or entry.get("name") or f"item-{entry.get('item_id')}").strip()
                        if base_folder_path and entry_folder.startswith(base_folder_path + "/"):
                            sub_folder = entry_folder[len(base_folder_path) + 1:]
                            rel = f"{base_name}/{sub_folder}/{display_name}"
                        elif base_folder_path and entry_folder == base_folder_path:
                            rel = f"{base_name}/{display_name}"
                        elif entry_folder:
                            rel = f"{entry_folder}/{display_name}"
                        else:
                            rel = f"{base_name}/{display_name}"
                        expanded.append(
                            _ExpandedFile(
                                source_key=f"telegram:{entry.get('item_id')}",
                                source_kind="telegram",
                                source_path=normalize_relative_path(rel),
                                relative_path=normalize_relative_path(rel),
                                name=display_name,
                                size=int(entry.get("size") or entry.get("file_size") or 0),
                                metadata={
                                    "item_id": entry.get("item_id"),
                                    "message_id": entry.get("message_id"),
                                    "size": entry.get("size", entry.get("file_size")),
                                    "chat_id": entry.get("chat_id"),
                                    "folder_id": entry.get("folder_id"),
                                    "folder_path": entry_folder,
                                    "display_name": display_name,
                                    "keywords": str(entry.get("keywords") or "").strip(),
                                },
                            )
                        )
                else:
                    resolved_item = item
                    resolve_item_size = getattr(self.telegram, "resolve_item_size", None)
                    if callable(resolve_item_size):
                        resolved_item = resolve_item_size(item)
                    display_name = str(resolved_item.get("display_name") or resolved_item.get("name") or f"item-{resolved_item.get('item_id')}").strip()
                    folder_path = normalize_relative_path(resolved_item.get("folder_path"))
                    expanded.append(
                        _ExpandedFile(
                            source_key=f"telegram:{resolved_item.get('item_id')}",
                            source_kind="telegram",
                            source_path=normalize_relative_path(f"{folder_path}/{display_name}" if folder_path else display_name),
                            relative_path=normalize_relative_path(display_name),
                            name=display_name,
                            size=int(resolved_item.get("size") or 0),
                            metadata={
                                "item_id": resolved_item.get("item_id"),
                                "message_id": resolved_item.get("message_id"),
                                "size": resolved_item.get("size", resolved_item.get("file_size")),
                                "size_known": resolved_item.get("size_known", True),
                                "chat_id": resolved_item.get("chat_id"),
                                "folder_id": resolved_item.get("folder_id"),
                                "folder_path": folder_path,
                                "display_name": display_name,
                                "keywords": str(resolved_item.get("keywords") or "").strip(),
                            },
                        )
                    )
            return expanded

        raise ValueError(f"Jenis endpoint sumber tidak didukung: {kind}")

    def _resolve_rclone_collision(
        self,
        remote: str,
        target_path: str,
        src_size: int,
        *,
        overwrite_diff: bool = False,
    ) -> tuple[str, str]:
        """Return (action, resolved_path) where action is 'copy' | 'skip_duplicate' | 'suffixed' | 'overwrite'."""
        assert self.rclone is not None
        existing = self.rclone.stat_file(remote, target_path)
        if existing is None:
            return "copy", target_path
        existing_size = int(existing.get("size") or 0)
        if existing_size == src_size:
            return "skip_duplicate", target_path
        if overwrite_diff:
            return "overwrite", target_path
        parent, name = _split_dir_name(target_path)
        siblings = self.rclone.list_files(remote, parent, recursive=False)
        existing_names = {
            str(entry.get("name") or posixpath.basename(str(entry.get("path") or "")))
            for entry in siblings
            if not entry.get("is_dir")
        }
        existing_names.add(name)
        new_name = collision_free_filename(name, existing_names)
        return "suffixed", _join_rel(parent, new_name)

    def _resolve_workspace_collision(
        self,
        target_path: Path,
        src_size: int,
        *,
        overwrite_diff: bool = False,
    ) -> tuple[str, Path]:
        if not target_path.exists():
            return "copy", target_path
        if target_path.is_file() and target_path.stat().st_size == src_size:
            return "skip_duplicate", target_path
        if overwrite_diff and target_path.is_file():
            return "overwrite", target_path
        parent = target_path.parent
        existing_names = {entry.name for entry in parent.iterdir()} if parent.exists() else set()
        existing_names.add(target_path.name)
        new_name = collision_free_filename(target_path.name, existing_names)
        return "suffixed", parent / new_name

    def _resolve_telegram_collision(
        self,
        folder_path: str,
        display_name: str,
        src_size: int,
        *,
        overwrite_diff: bool = False,
    ) -> tuple[str, str]:
        assert self.telegram is not None
        existing = self.telegram.find_existing_item(folder_path=folder_path, display_name=display_name)
        if existing is None:
            return "copy", display_name
        existing_size = int(existing.get("size") or existing.get("file_size") or 0)
        if existing_size == src_size:
            return "skip_duplicate", display_name
        if overwrite_diff:
            return "overwrite", display_name
        siblings = self.telegram.list_folder_items(folder_path=folder_path, recursive=False)
        existing_names = {
            str(entry.get("display_name") or entry.get("name") or "")
            for entry in siblings
        }
        existing_names.add(display_name)
        return "suffixed", collision_free_filename(display_name, existing_names)

    def _ensure_staged_local(
        self,
        file: _ExpandedFile,
        staging_dir: Path,
        staged_cache: dict[str, Path],
    ) -> Path:
        if file.source_kind == "workspace":
            return Path(file.source_path)
        with self._staging_lock_for(file.source_key):
            if file.source_key in staged_cache and staged_cache[file.source_key].exists():
                return staged_cache[file.source_key]
            return self._stage_local_unlocked(file, staging_dir, staged_cache)

    def _stage_local_unlocked(
        self,
        file: _ExpandedFile,
        staging_dir: Path,
        staged_cache: dict[str, Path],
    ) -> Path:
        self._check_disk_space(file.size)
        staging_dir.mkdir(parents=True, exist_ok=True)
        local_target = staging_dir / file.relative_path
        local_target.parent.mkdir(parents=True, exist_ok=True)
        if file.source_kind == "rclone":
            assert self.rclone is not None
            self.rclone.download_to_local(file.metadata["remote"], file.source_path, local_target)
        elif file.source_kind == "telegram":
            assert self.telegram is not None
            self.telegram.download_item(file.metadata, local_target)
        else:
            raise ValueError(f"Sumber tidak dapat di-stage: {file.source_kind}")
        staged_cache[file.source_key] = local_target
        return local_target

    def _execute_leg(
        self,
        file: _ExpandedFile,
        route: dict[str, Any],
        staging_dir: Path,
        staged_cache: dict[str, Path],
        *,
        mode: str = "copy",
    ) -> dict[str, Any]:
        dest = route["destination"]
        dest_id = route["destination_id"]
        dest_kind = dest["kind"]
        method = route["method"]
        leg_key = f"{file.source_key}::{dest_id}"

        base_leg: dict[str, Any] = {
            "leg_key": leg_key,
            "source_key": file.source_key,
            "source_name": file.name,
            "relative_path": file.relative_path,
            "size": file.size,
            "destination_id": dest_id,
            "destination_label": dest["label"],
            "method": method,
            "fallback_used": False,
            "collision": "none",
            "resolved_path": "",
            "status": "pending",
            "error": None,
        }

        try:
            if dest_kind == "rclone":
                if self.rclone is None:
                    raise RuntimeError("Adapter rclone tidak tersedia pada worker.")
                dst_remote = dest["remote"]
                target_rel = _join_rel(dest["path"], file.relative_path)
                action, resolved_rel = self._resolve_rclone_collision(
                    dst_remote,
                    target_rel,
                    file.size,
                    overwrite_diff=(mode == "sync"),
                )
                base_leg["resolved_path"] = f"{dst_remote}:/{resolved_rel}"
                if action == "skip_duplicate":
                    base_leg["collision"] = "skipped_duplicate"
                    base_leg["status"] = "skipped_duplicate"
                    return base_leg
                if action in {"suffixed", "overwrite"}:
                    base_leg["collision"] = action

                if file.source_kind == "rclone":
                    src_remote = file.metadata["remote"]
                    if method == "provider_side":
                        try:
                            self.rclone.copy_server_side(
                                src_remote,
                                file.source_path,
                                dst_remote,
                                resolved_rel,
                                across_configs=bool(route.get("server_side_across_configs")),
                            )
                            base_leg["status"] = "succeeded"
                            return base_leg
                        except Exception as direct_exc:
                            # Fallback to relay ONLY if we prove the destination did NOT receive the file.
                            try:
                                probe = self.rclone.stat_file(dst_remote, resolved_rel)
                            except Exception as probe_exc:
                                base_leg["status"] = "ambiguous"
                                base_leg["error"] = (
                                    f"Salin langsung gagal ({direct_exc}) dan verifikasi tujuan tidak dapat dipastikan ({probe_exc})."
                                )
                                return base_leg
                            if probe is not None:
                                base_leg["status"] = "ambiguous"
                                base_leg["error"] = (
                                    f"Salin langsung gagal ({direct_exc}), namun file terdeteksi di tujuan; perlu rekonsiliasi."
                                )
                                return base_leg
                            # Proven absent -> safe relay fallback
                            base_leg["fallback_used"] = True
                            base_leg["method"] = "worker_relay"
                            self.rclone.copy_relay(src_remote, file.source_path, dst_remote, resolved_rel)
                            base_leg["status"] = "succeeded"
                            return base_leg
                    else:
                        self.rclone.copy_relay(src_remote, file.source_path, dst_remote, resolved_rel)
                        base_leg["status"] = "succeeded"
                        return base_leg

                # Source is Workspace or Telegram -> upload local/staged file to rclone
                local_file = self._ensure_staged_local(file, staging_dir, staged_cache)
                self.rclone.upload_from_local(local_file, dst_remote, resolved_rel)
                base_leg["status"] = "succeeded"
                return base_leg

            if dest_kind == "workspace":
                dst_dir = _safe_workspace_resolve(self.workspace_root, dest["path"])
                raw_target = _safe_workspace_resolve(self.workspace_root, str(dst_dir / file.relative_path))
                action, final_target = self._resolve_workspace_collision(
                    raw_target,
                    file.size,
                    overwrite_diff=(mode == "sync"),
                )
                final_target = _safe_workspace_resolve(self.workspace_root, str(final_target))
                rel_display = final_target.relative_to(self.workspace_root).as_posix()
                base_leg["resolved_path"] = f"/workspace/{rel_display}"
                if action == "skip_duplicate":
                    base_leg["collision"] = "skipped_duplicate"
                    base_leg["status"] = "skipped_duplicate"
                    return base_leg
                if action in {"suffixed", "overwrite"}:
                    base_leg["collision"] = action

                self._check_disk_space(file.size)
                final_target.parent.mkdir(parents=True, exist_ok=True)
                if file.source_kind == "workspace":
                    shutil.copy2(Path(file.source_path), final_target)
                elif file.source_kind == "rclone":
                    assert self.rclone is not None
                    self.rclone.download_to_local(file.metadata["remote"], file.source_path, final_target)
                elif file.source_kind == "telegram":
                    assert self.telegram is not None
                    self.telegram.download_item(file.metadata, final_target)
                ensure_workspace_permissions(
                    final_target, workspace_root=self.workspace_root, recursive=False
                )
                base_leg["status"] = "succeeded"
                return base_leg

            if dest_kind == "telegram":
                if self.telegram is None:
                    raise RuntimeError("Adapter Telegram Storage (TDL) tidak tersedia pada worker.")
                rel_parent, rel_name = _split_dir_name(file.relative_path)
                dst_folder_path = _join_rel(dest["folder_path"], rel_parent)
                if file.source_kind == "telegram":
                    display_name = str(file.metadata.get("display_name") or rel_name)
                    keywords = str(file.metadata.get("keywords") or "")
                else:
                    display_name = rel_name
                    keywords = ""

                action, resolved_name = self._resolve_telegram_collision(
                    dst_folder_path, display_name, file.size, overwrite_diff=(mode == "sync")
                )
                base_leg["resolved_path"] = (
                    f"Telegram:/{dst_folder_path}/{resolved_name}"
                    if dst_folder_path
                    else f"Telegram:/{resolved_name}"
                )
                if action == "skip_duplicate":
                    base_leg["collision"] = "skipped_duplicate"
                    base_leg["status"] = "skipped_duplicate"
                    return base_leg
                if action == "suffixed":
                    base_leg["collision"] = "suffixed"
                elif action == "overwrite":
                    base_leg["collision"] = "overwritten"

                local_file = self._ensure_staged_local(file, staging_dir, staged_cache)
                uploaded = self.telegram.upload_item(
                    local_file,
                    folder_id=dest.get("folder_id") if not rel_parent else None,
                    folder_path=dst_folder_path,
                    display_name=resolved_name,
                    keywords=keywords,
                )
                base_leg["catalog_item_id"] = uploaded.get("item_id")
                base_leg["metadata"] = {
                    "folder_path": dst_folder_path,
                    "display_name": resolved_name,
                    "keywords": keywords,
                }
                base_leg["status"] = "succeeded"
                return base_leg

            raise ValueError(f"Jenis endpoint tujuan tidak didukung: {dest_kind}")
        except Exception as exc:
            base_leg["status"] = "failed"
            base_leg["error"] = str(exc)
            return base_leg

    def _cleanup_source_file(self, file: _ExpandedFile) -> dict[str, Any]:
        record: dict[str, Any] = {
            "source_key": file.source_key,
            "source_name": file.name,
            "source_kind": file.source_kind,
            "status": "pending",
            "error": None,
        }
        if file.workspace_identity:
            record["workspace_identity"] = dict(file.workspace_identity)
        try:
            if file.source_kind == "workspace":
                target = _safe_workspace_resolve(self.workspace_root, file.source_path)
                if not target.exists():
                    record["status"] = "deleted"
                    return record
                st = target.stat()
                expected = file.workspace_identity or {}
                if expected and (
                    int(st.st_size) != expected.get("size")
                    or int(st.st_mtime_ns) != expected.get("mtime_ns")
                    or int(st.st_ino) != expected.get("ino")
                ):
                    record["status"] = "failed"
                    record["error"] = (
                        "SOURCE_CHANGED: file sumber Workspace berubah sejak job dimulai; sumber dipertahankan."
                    )
                    return record
                target.unlink()
                record["status"] = "deleted"
                return record

            if file.source_kind == "rclone":
                if self.rclone is None:
                    raise RuntimeError("Adapter rclone tidak tersedia untuk menghapus sumber.")
                self.rclone.delete_file(file.metadata["remote"], file.source_path)
                record["status"] = "deleted"
                return record

            if file.source_kind == "telegram":
                if self.telegram is None:
                    raise RuntimeError("Adapter Telegram Storage tidak tersedia untuk menghapus sumber.")
                self.telegram.delete_item(file.metadata)
                record["status"] = "deleted"
                return record

            raise ValueError(f"Jenis sumber tidak didukung untuk cleanup: {file.source_kind}")
        except Exception as exc:
            record["status"] = "failed"
            record["error"] = str(exc)
            return record

    def _destination_inventory_for_route(
        self, route: dict[str, Any]
    ) -> tuple[InventorySnapshot, Any | None]:
        dest = route["destination"]
        dest_kind = dest["kind"]
        if dest_kind == "rclone" and self.rclone is not None:
            dst_remote = dest["remote"]
            dst_base = normalize_relative_path(dest.get("path") or "")

            def _stat_rclone(rel: str) -> InventoryItem | None:
                target_path = f"{dst_base}/{rel}" if dst_base else rel
                found = self.rclone.stat_file(dst_remote, target_path)
                if found is None:
                    return None
                raw_size = found.get("size")
                size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                return InventoryItem(
                    rel_path=rel,
                    name=str(found.get("name") or posixpath.basename(rel)),
                    kind="file",
                    size=size,
                )

            try:
                try:
                    entries = self.rclone.list_files(
                        dst_remote, dst_base, recursive=True, allow_missing=True
                    )
                except TypeError:
                    entries = self.rclone.list_files(dst_remote, dst_base, recursive=True)
                items: list[InventoryItem] = []
                prefix = f"{dst_base}/" if dst_base else ""
                for entry in entries or []:
                    if not isinstance(entry, dict):
                        continue
                    raw_p = normalize_relative_path(str(entry.get("path") or entry.get("name") or ""))
                    if prefix and raw_p.startswith(prefix):
                        rel = raw_p[len(prefix) :]
                    elif dst_base and raw_p == dst_base:
                        continue
                    else:
                        rel = raw_p
                    if not rel:
                        continue
                    is_dir = bool(entry.get("is_dir"))
                    raw_size = entry.get("size")
                    size = int(raw_size) if not is_dir and isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                    items.append(
                        InventoryItem(
                            rel_path=rel,
                            name=str(entry.get("name") or posixpath.basename(rel)),
                            kind="dir" if is_dir else "file",
                            size=size,
                        )
                    )
                return InventorySnapshot(items=items, complete=True), _stat_rclone
            except Exception as exc:
                return InventorySnapshot(items=[], complete=False, error=str(exc)), _stat_rclone

        if dest_kind == "workspace":
            try:
                dst_dir = _safe_workspace_resolve(self.workspace_root, dest.get("path") or "")
            except Exception as exc:
                return InventorySnapshot(items=[], complete=False, error=str(exc)), None
            return scan_workspace_inventory(dst_dir), (
                lambda rel: exact_workspace_target_check(dst_dir, rel)
            )

        if dest_kind == "telegram" and self.telegram is not None:
            dst_base = normalize_relative_path(dest.get("folder_path") or "")
            folder_id = dest.get("folder_id")

            def _stat_tg(rel: str) -> InventoryItem | None:
                parent = posixpath.dirname(rel)
                name = posixpath.basename(rel)
                folder = f"{dst_base}/{parent}" if dst_base and parent else (dst_base or parent)
                found = self.telegram.find_existing_item(folder_path=folder, display_name=name)
                if found is None:
                    return None
                raw_size = found.get("size", found.get("file_size"))
                size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                return InventoryItem(rel_path=rel, name=name, kind="file", size=size)

            try:
                listed = self.telegram.list_folder_items(
                    folder_id=folder_id,
                    folder_path=dst_base,
                    recursive=True,
                )
                items = []
                for entry in listed or []:
                    if not isinstance(entry, dict):
                        continue
                    ef = normalize_relative_path(str(entry.get("folder_path") or ""))
                    name = str(entry.get("display_name") or entry.get("name") or "").strip()
                    if not name:
                        continue
                    if dst_base:
                        if ef == dst_base:
                            sub = ""
                        elif ef.startswith(dst_base + "/"):
                            sub = ef[len(dst_base) + 1 :]
                        else:
                            continue
                    else:
                        sub = ef
                    rel = f"{sub}/{name}" if sub else name
                    raw_size = entry.get("size", entry.get("file_size"))
                    size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                    items.append(InventoryItem(rel_path=rel, name=name, kind="file", size=size))
                return InventorySnapshot(items=items, complete=True), _stat_tg
            except Exception as exc:
                return InventorySnapshot(items=[], complete=False, error=str(exc)), _stat_tg

        return InventorySnapshot(items=[], complete=False, error="Adapter tujuan tidak tersedia."), None

    def _preflight_transfer_routes(
        self,
        *,
        files: list[_ExpandedFile],
        routes: list[dict[str, Any]],
        completed_leg_keys: set[str],
        mode: str,
        source_complete: bool,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, bool]]:
        """Preflight all unfinished source-destination legs before transferring any data."""
        pre_legs_by_key: dict[str, dict[str, Any]] = {}
        dest_completeness: dict[str, bool] = {}
        preflight_mode = mode if mode in {"copy", "move", "sync"} else "copy"

        for route in routes:
            dest_id = route["destination_id"]
            dest_label = str(route["destination"]["label"])
            unfinished_files = [
                file for file in files if f"{file.source_key}::{dest_id}" not in completed_leg_keys
            ]
            if not unfinished_files:
                dest_completeness[dest_id] = True
                continue

            dest_inv, exact_check = self._destination_inventory_for_route(route)
            dest_completeness[dest_id] = dest_inv.complete
            src_items = [
                InventoryItem(
                    rel_path=file.relative_path,
                    name=file.name,
                    kind="file",
                    size=file.size,
                    metadata={"source_key": file.source_key, "file": file},
                )
                for file in unfinished_files
            ]
            plan = plan_inventory_preflight(
                src_items,
                dest_inv,
                mode=preflight_mode,  # type: ignore[arg-type]
                source_complete=source_complete,
                exact_target_check=exact_check,
            )
            for decision in plan.decisions:
                file_obj = decision.source.metadata.get("file")
                if not isinstance(file_obj, _ExpandedFile):
                    continue
                leg_key = f"{file_obj.source_key}::{dest_id}"
                if decision.action == "skip":
                    pre_legs_by_key[leg_key] = {
                        "leg_key": leg_key,
                        "source_key": file_obj.source_key,
                        "source_name": file_obj.name,
                        "relative_path": file_obj.relative_path,
                        "size": file_obj.size,
                        "destination_id": dest_id,
                        "destination_label": dest_label,
                        "method": route["method"],
                        "fallback_used": False,
                        "collision": "skip_duplicate",
                        "resolved_path": decision.target_rel_path,
                        "status": "skipped_duplicate",
                        "reason_code": decision.reason_code or "STORAGE_TARGET_EXISTS",
                        "error": None,
                    }
                elif decision.action == "preflight_failed":
                    pre_legs_by_key[leg_key] = {
                        "leg_key": leg_key,
                        "source_key": file_obj.source_key,
                        "source_name": file_obj.name,
                        "relative_path": file_obj.relative_path,
                        "size": file_obj.size,
                        "destination_id": dest_id,
                        "destination_label": dest_label,
                        "method": route["method"],
                        "fallback_used": False,
                        "collision": "none",
                        "resolved_path": "",
                        "status": "failed",
                        "error_code": decision.reason_code or "PREFLIGHT_TARGET_UNVERIFIED",
                        "error": decision.reason or "Target tidak dapat diperiksa saat preflight.",
                    }
        return pre_legs_by_key, dest_completeness

    def execute(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Run the full transfer plan and return the aggregate job result."""
        mode = str(payload.get("mode") or "copy").lower()
        routes = list(payload.get("routes") or [])
        completed_leg_keys = set(payload.get("completed_leg_keys") or [])
        completed_cleanups = set(payload.get("completed_cleanup_keys") or [])
        staging_dir = self._staging_dir(job_id)
        staged_cache: dict[str, Path] = {}
        mode_tag = mode.upper()
        source_label = str((payload.get("source") or {}).get("label") or (payload.get("source") or {}).get("kind") or "sumber")
        dest_labels = ", ".join(str(r["destination"]["label"]) for r in routes)

        self._log(f"[TRANSFER] Mode: {mode_tag} | Memindai sumber {source_label}...")
        self._emit(
            [],
            routes,
            [],
            [],
            phase="scanning",
            message=f"[{mode_tag}] Memindai sumber {source_label}…",
        )

        files = self._expand_sources(payload)
        source_complete = bool(payload.get("_source_inventory_complete", True))
        total_legs = len(files) * len(routes)
        total_bytes = sum(max(0, int(f.size)) for f in files) * len(routes)
        completed_bytes = 0
        legs: list[dict[str, Any]] = []
        source_cleanup: list[dict[str, Any]] = []
        interrupted = False
        set_rclone_cb = getattr(self.rclone, "set_progress_callback", None)

        pre_legs_by_key, dest_completeness = self._preflight_transfer_routes(
            files=files,
            routes=routes,
            completed_leg_keys=completed_leg_keys,
            mode=mode,
            source_complete=source_complete,
        )
        if pre_legs_by_key:
            pre_skipped = [leg for leg in pre_legs_by_key.values() if leg["status"] == "skipped_duplicate"]
            if pre_skipped:
                self._log(f"[{mode_tag}] Preflight: {len(pre_skipped)} leg duplikat dilewati sebelum transfer.")
            self._emit(
                files,
                routes,
                list(pre_legs_by_key.values()),
                source_cleanup,
                phase="preflight",
                message=f"[{mode_tag}] Preflight: {len(pre_skipped)} leg dilewati",
                total_bytes=total_bytes,
                completed_bytes=completed_bytes,
            )

        self._log(
            f"[TRANSFER] Mode: {mode_tag} | Sumber: {source_label} | Tujuan: {dest_labels} "
            f"| Total: {len(files)} file × {len(routes)} tujuan = {total_legs} leg ({_fmt_bytes(total_bytes)})"
        )
        self._emit(
            files,
            routes,
            legs,
            source_cleanup,
            phase="transferring",
            message=f"[{mode_tag}] Siap memproses {total_legs} leg ({_fmt_bytes(total_bytes)}) → {dest_labels}",
            total_bytes=total_bytes,
            completed_bytes=completed_bytes,
        )

        service_groups_map: dict[str, list[dict[str, Any]]] = {}
        for route in routes:
            svc_key = self._destination_service_key(route)
            service_groups_map.setdefault(svc_key, []).append(route)
        service_groups = list(service_groups_map.values())
        use_parallel = len(service_groups) > 1 and len(files) > 0
        max_parallel_workers = min(len(service_groups), 4) if use_parallel else 1
        source_kind = str((payload.get("source") or {}).get("kind") or "").strip().lower()
        needs_staging = source_kind == "telegram" or (
            source_kind == "rclone"
            and any(str(r["destination"].get("kind") or "").lower() == "telegram" for r in routes)
        )
        if use_parallel:
            mode_note = "per-file (staging aman disk)" if needs_staging else "lintas file"
            self._log(
                f"[TRANSFER] Multi-layanan ({len(service_groups)} cloud/layanan tujuan): "
                f"menjalankan paralel {mode_note} (maks {max_parallel_workers} bersamaan)."
            )

        slot_order = list(service_groups_map.keys())
        default_tg_profile = str(
            payload.get("_tdl_sender_profile") or payload.get("owner_profile") or ""
        ).strip()

        class _TransferRunState:
            def __init__(self) -> None:
                self.lock = threading.RLock()
                self.leg_counter = 0
                self.completed_bytes = completed_bytes
                self.interrupted = interrupted
                self.in_flight_bytes: dict[str, int] = {}
                self.active_slots: dict[str, dict[str, Any]] = {}
                self.recent_errors: list[dict[str, Any]] = []
                self.file_legs: dict[str, list[dict[str, Any]]] = {f.source_key: [] for f in files}
                self.file_remaining: dict[str, int] = {f.source_key: len(routes) for f in files}

            def aggregate_bytes(self) -> int:
                return self.completed_bytes + sum(self.in_flight_bytes.values())

            def active_items_snapshot(self) -> list[dict[str, Any]]:
                ordered = [dict(self.active_slots[k]) for k in slot_order if k in self.active_slots]
                for k, slot in self.active_slots.items():
                    if k not in slot_order:
                        ordered.append(dict(slot))
                return ordered

            def aggregate_transfer(self, total_b: int) -> dict[str, Any]:
                agg = self.aggregate_bytes()
                active_speeds = [
                    int(slot["speed_bps"])
                    for slot in self.active_slots.values()
                    if slot.get("status") in {"transferring", "uploading"}
                    and isinstance(slot.get("speed_bps"), (int, float))
                    and slot["speed_bps"] > 0
                ]
                total_speed = sum(active_speeds) if active_speeds else None
                eta = (
                    int(max(0, total_b - agg) / total_speed)
                    if total_speed and total_b > 0
                    else None
                )
                return {
                    "bytes_current": agg,
                    "bytes_total": total_b,
                    "speed_bps": total_speed,
                    "eta_seconds": eta,
                }

        state = _TransferRunState()

        def _make_cancelled_leg(file: _ExpandedFile, route: dict[str, Any]) -> dict[str, Any]:
            dest_id = route["destination_id"]
            return {
                "leg_key": f"{file.source_key}::{dest_id}",
                "source_key": file.source_key,
                "source_name": file.name,
                "relative_path": file.relative_path,
                "size": file.size,
                "destination_id": dest_id,
                "destination_label": route["destination"]["label"],
                "method": route["method"],
                "fallback_used": False,
                "collision": "none",
                "resolved_path": "",
                "status": "pending",
                "error": "Dibatalkan sebelum selesai.",
            }

        def _finalize_file_if_ready(file: _ExpandedFile) -> None:
            with state.lock:
                remaining = state.file_remaining.get(file.source_key, 0) - 1
                state.file_remaining[file.source_key] = remaining
                if remaining != 0:
                    return
                f_legs = list(state.file_legs.get(file.source_key, []))
                is_interrupted = state.interrupted

            staged_file = staged_cache.pop(file.source_key, None)
            if staged_file is not None and staged_file.exists():
                try:
                    staged_file.unlink()
                except OSError:
                    pass

            if mode == "move" and not is_interrupted and file.source_key not in completed_cleanups:
                all_complete = len(f_legs) == len(routes) and all(
                    lg["status"] in {"succeeded", "skipped_duplicate"} for lg in f_legs
                )
                if all_complete:
                    cleanup_rec = self._cleanup_source_file(file)
                    if cleanup_rec["status"] == "deleted":
                        self._log(f"[MOVE] Hapus sumber berhasil: {file.relative_path}")
                    else:
                        self._log(f"[MOVE] Gagal hapus sumber {file.relative_path}: {cleanup_rec.get('error')}")
                else:
                    cleanup_rec = {
                        "source_key": file.source_key,
                        "source_name": file.name,
                        "source_kind": file.source_kind,
                        "status": "retained",
                        "error": "Sumber dipertahankan karena sebagian tujuan gagal atau ambigu.",
                    }
                    self._log(f"[MOVE] Sumber dipertahankan: {file.relative_path} (sebagian tujuan gagal)")
                with state.lock:
                    source_cleanup.append(cleanup_rec)
                    self._emit(
                        files,
                        routes,
                        list(legs),
                        list(source_cleanup),
                        phase="cleanup",
                        message=f"[MOVE] Membersihkan sumber {file.name} ({cleanup_rec['status']})",
                        total_bytes=total_bytes,
                        completed_bytes=state.completed_bytes,
                    )

        def _run_single_leg(file: _ExpandedFile, route: dict[str, Any]) -> None:
            dest_id = route["destination_id"]
            dest_label = str(route["destination"]["label"])
            leg_key = f"{file.source_key}::{dest_id}"
            with state.lock:
                state.leg_counter += 1
                my_idx = state.leg_counter

            if self.is_cancelled():
                with state.lock:
                    state.interrupted = True
                    if leg_key not in completed_leg_keys:
                        leg = _make_cancelled_leg(file, route)
                        legs.append(leg)
                        state.file_legs[file.source_key].append(leg)
                _finalize_file_if_ready(file)
                return

            if leg_key in pre_legs_by_key:
                leg = dict(pre_legs_by_key[leg_key])
                if leg["status"] == "skipped_duplicate":
                    self._log(
                        f"[{my_idx}/{total_legs}] LEWATI duplikat ({_fmt_bytes(file.size)}): "
                        f"{file.relative_path} -> {dest_label}"
                    )
                else:
                    self._log(
                        f"[{my_idx}/{total_legs}] GAGAL: {file.relative_path} -> {dest_label}: "
                        f"{leg.get('error') or 'preflight gagal'}"
                    )
            elif leg_key in completed_leg_keys:
                leg = {
                    "leg_key": leg_key,
                    "source_key": file.source_key,
                    "source_name": file.name,
                    "relative_path": file.relative_path,
                    "size": file.size,
                    "destination_id": dest_id,
                    "destination_label": dest_label,
                    "method": route["method"],
                    "fallback_used": False,
                    "collision": "none",
                    "resolved_path": "",
                    "status": "succeeded",
                    "resumed_skipped": True,
                    "error": None,
                }
                self._log(f"[{my_idx}/{total_legs}] LEWATI (sudah selesai di job sebelumnya): {file.relative_path} -> {dest_label}")
            else:
                method_label = "langsung" if route["method"] == "provider_side" else "relay"
                item_display = f"{file.name} → {dest_label}"
                svc_key = self._destination_service_key(route)
                is_telegram_dest = (
                    str(route["destination"].get("kind") or "").strip().lower() == "telegram"
                )
                self._log(
                    f"[{my_idx}/{total_legs}] MULAI ({method_label}) "
                    f"{file.relative_path} ({_fmt_bytes(file.size)}) -> {dest_label}"
                )
                with state.lock:
                    state.active_slots[svc_key] = {
                        "leg_key": leg_key,
                        "destination_id": dest_id,
                        "destination_label": dest_label,
                        "name": file.name,
                        "status": "uploading" if is_telegram_dest else "transferring",
                        "bytes_current": 0,
                        "bytes_total": max(0, int(file.size)),
                        "percent": None if is_telegram_dest else 0.0,
                        "speed_bps": None,
                        "eta_seconds": None,
                        "indeterminate": bool(is_telegram_dest),
                        "profile": default_tg_profile if (is_telegram_dest and default_tg_profile) else None,
                        "error": None,
                    }
                    self._emit(
                        files,
                        routes,
                        list(legs),
                        list(source_cleanup),
                        phase="transferring",
                        message=f"[{mode_tag}] {my_idx}/{total_legs} · {item_display}",
                        current_item={
                            "name": item_display,
                            "index": my_idx,
                            "total": total_legs,
                            "bytes_current": 0,
                            "bytes_total": max(0, int(file.size)),
                            "percent": 0.0,
                        },
                        transfer=state.aggregate_transfer(total_bytes),
                        active_items=state.active_items_snapshot(),
                        recent_errors=list(state.recent_errors),
                        total_bytes=total_bytes,
                        completed_bytes=state.aggregate_bytes(),
                    )
                last_emit = [0.0]

                def _on_live_stats(
                    stats: dict[str, Any],
                    *,
                    _idx: int = my_idx,
                    _display: str = item_display,
                    _fsize: int = max(0, int(file.size)),
                    _lkey: str = leg_key,
                    _skey: str = svc_key,
                ) -> None:
                    now = time.monotonic()
                    if now - last_emit[0] < 1.0:
                        return
                    last_emit[0] = now
                    cur_b = max(0, int(stats.get("bytes_current") or 0))
                    tot_b = int(stats.get("bytes_total") or _fsize or 0)
                    pct = stats.get("percent")
                    if pct is None and tot_b > 0:
                        pct = min(100.0, max(0.0, cur_b * 100.0 / tot_b))
                    spd = stats.get("speed_bps") or stats.get("batch_speed_bps")
                    eta = stats.get("eta_seconds")
                    if eta is None:
                        eta = stats.get("batch_eta_seconds")
                    with state.lock:
                        state.in_flight_bytes[_lkey] = min(cur_b, _fsize) if _fsize > 0 else cur_b
                        slot = state.active_slots.get(_skey)
                        if slot is not None and slot.get("leg_key") == _lkey:
                            slot["bytes_current"] = cur_b
                            slot["bytes_total"] = tot_b
                            slot["percent"] = round(float(pct), 1) if pct is not None else None
                            slot["speed_bps"] = int(spd) if spd else None
                            slot["eta_seconds"] = int(eta) if eta is not None else None
                            slot["indeterminate"] = False
                        agg = state.aggregate_bytes()
                        self._emit(
                            files,
                            routes,
                            list(legs),
                            list(source_cleanup),
                            phase="transferring",
                            message=f"[{mode_tag}] {_idx}/{total_legs} · {_display}",
                            current_item={
                                "name": _display,
                                "index": _idx,
                                "total": total_legs,
                                "bytes_current": cur_b,
                                "bytes_total": tot_b,
                                "percent": round(float(pct), 1) if pct is not None else None,
                            },
                            transfer=state.aggregate_transfer(total_bytes),
                            active_items=state.active_items_snapshot(),
                            recent_errors=list(state.recent_errors),
                            total_bytes=total_bytes,
                            completed_bytes=agg,
                        )

                leg_started = time.monotonic()
                if callable(set_rclone_cb):
                    set_rclone_cb(_on_live_stats)
                try:
                    leg = self._execute_leg(file, route, staging_dir, staged_cache, mode=mode)
                finally:
                    if callable(set_rclone_cb):
                        set_rclone_cb(None)
                    with state.lock:
                        state.in_flight_bytes.pop(leg_key, None)
                elapsed = time.monotonic() - leg_started
                st = leg["status"]
                if st == "skipped_duplicate":
                    self._log(
                        f"[{my_idx}/{total_legs}] LEWATI duplikat ({_fmt_bytes(file.size)}): "
                        f"{file.relative_path} -> {dest_label}"
                    )
                elif st == "succeeded":
                    extra = []
                    if leg.get("collision") and leg["collision"] != "none":
                        extra.append(str(leg["collision"]))
                    if leg.get("fallback_used"):
                        extra.append("fallback relay")
                    tag = f" ({', '.join(extra)})" if extra else ""
                    self._log(
                        f"[{my_idx}/{total_legs}] SELESAI{tag} ({elapsed:.1f} dtk): "
                        f"{file.relative_path} ({_fmt_bytes(file.size)}) -> {dest_label}"
                    )
                elif st == "ambiguous":
                    self._log(
                        f"[{my_idx}/{total_legs}] AMBIGU: {file.relative_path} -> {dest_label}: "
                        f"{leg.get('error') or 'hasil tidak pasti'}"
                    )
                else:
                    self._log(
                        f"[{my_idx}/{total_legs}] GAGAL: {file.relative_path} -> {dest_label}: "
                        f"{leg.get('error') or 'transfer gagal'}"
                    )

            with state.lock:
                state.completed_bytes += max(0, int(file.size))
                legs.append(leg)
                state.file_legs[file.source_key].append(leg)
                svc_key = self._destination_service_key(route)
                st_done = leg["status"]
                slot_status = (
                    "done"
                    if st_done == "succeeded"
                    else "skipped"
                    if st_done == "skipped_duplicate"
                    else "ambiguous"
                    if st_done == "ambiguous"
                    else "failed"
                )
                err_text = str(leg.get("error") or "").strip() or None
                is_ok = st_done in {"succeeded", "skipped_duplicate"}
                prev_slot = state.active_slots.get(svc_key) or {}
                state.active_slots[svc_key] = {
                    "leg_key": leg_key,
                    "destination_id": dest_id,
                    "destination_label": dest_label,
                    "name": file.name,
                    "status": slot_status,
                    "bytes_current": max(0, int(file.size)) if is_ok else int(prev_slot.get("bytes_current") or 0),
                    "bytes_total": max(0, int(file.size)),
                    "percent": 100.0 if is_ok else prev_slot.get("percent"),
                    "speed_bps": None,
                    "eta_seconds": None,
                    "indeterminate": False,
                    "profile": prev_slot.get("profile"),
                    "error": err_text if not is_ok else None,
                }
                if st_done in {"failed", "ambiguous"}:
                    state.recent_errors.append(
                        {
                            "leg_key": leg_key,
                            "name": file.name,
                            "destination_label": dest_label,
                            "status": st_done,
                            "error": err_text or "Transfer gagal.",
                        }
                    )
                    if len(state.recent_errors) > 10:
                        state.recent_errors = state.recent_errors[-10:]
                self._emit(
                    files,
                    routes,
                    list(legs),
                    list(source_cleanup),
                    phase="transferring",
                    message=f"[{mode_tag}] {len(legs)}/{total_legs} selesai · {file.name} ({leg['status']})",
                    current_item={
                        "name": f"{file.name} → {dest_label}",
                        "index": my_idx,
                        "total": total_legs,
                        "bytes_current": max(0, int(file.size)),
                        "bytes_total": max(0, int(file.size)),
                        "percent": 100.0 if is_ok else None,
                    },
                    transfer=state.aggregate_transfer(total_bytes),
                    active_items=state.active_items_snapshot(),
                    recent_errors=list(state.recent_errors),
                    total_bytes=total_bytes,
                    completed_bytes=state.aggregate_bytes(),
                )
            _finalize_file_if_ready(file)

        def _mark_group_file_cancelled(file: _ExpandedFile, group_routes: list[dict[str, Any]]) -> None:
            with state.lock:
                state.interrupted = True
                for route in group_routes:
                    leg_key = f"{file.source_key}::{route['destination_id']}"
                    if leg_key not in completed_leg_keys:
                        leg = _make_cancelled_leg(file, route)
                        legs.append(leg)
                        state.file_legs[file.source_key].append(leg)
            for _ in group_routes:
                _finalize_file_if_ready(file)

        def _run_group_for_file(file: _ExpandedFile, group_routes: list[dict[str, Any]]) -> None:
            if self.is_cancelled():
                _mark_group_file_cancelled(file, group_routes)
                return
            for route in group_routes:
                _run_single_leg(file, route)

        def _run_service_group(group_routes: list[dict[str, Any]]) -> None:
            for file in files:
                _run_group_for_file(file, group_routes)

        try:
            if use_parallel and needs_staging:
                # Bound staging disk usage to 1 file at a time while still fanning out
                # across distinct destination services in parallel.
                with ThreadPoolExecutor(
                    max_workers=max_parallel_workers,
                    thread_name_prefix=f"storage-xfer-{job_id[:8]}",
                ) as pool:
                    for file in files:
                        if self.is_cancelled():
                            _mark_group_file_cancelled(file, routes)
                            continue
                        futures = [pool.submit(_run_group_for_file, file, grp) for grp in service_groups]
                        for fut in futures:
                            fut.result()
            elif use_parallel:
                with ThreadPoolExecutor(
                    max_workers=max_parallel_workers,
                    thread_name_prefix=f"storage-xfer-{job_id[:8]}",
                ) as pool:
                    futures = [pool.submit(_run_service_group, grp) for grp in service_groups]
                    for fut in futures:
                        fut.result()
            else:
                _run_service_group(routes)
        finally:
            completed_bytes = state.completed_bytes
            interrupted = state.interrupted
            if callable(set_rclone_cb):
                set_rclone_cb(None)
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

        sync_pruned: list[dict[str, Any]] = []
        if mode == "sync" and not interrupted:
            self._log("[SYNC] Memeriksa file ekstra di folder tujuan...")
            self._emit(
                files,
                routes,
                legs,
                source_cleanup,
                phase="sync_pruning",
                message="[SYNC] Memeriksa & membersihkan file ekstra di tujuan…",
                total_bytes=total_bytes,
                completed_bytes=completed_bytes,
            )
            sync_pruned = self._prune_sync_extras(
                payload,
                files,
                routes,
                legs,
                source_complete=source_complete,
                dest_completeness=dest_completeness,
            )
            for item in sync_pruned:
                if item["status"] == "deleted":
                    self._log(f"[SYNC] Hapus file ekstra: {item['path']}")
                else:
                    self._log(f"[SYNC] Gagal hapus file ekstra {item['path']}: {item.get('error')}")

        succeeded_legs = sum(1 for leg in legs if leg["status"] == "succeeded")
        skipped_legs = sum(1 for leg in legs if leg["status"] == "skipped_duplicate")
        failed_legs = sum(1 for leg in legs if leg["status"] == "failed")
        pending_legs = sum(1 for leg in legs if leg["status"] == "pending")
        ambiguous_legs = sum(1 for leg in legs if leg["status"] == "ambiguous")
        cleanup_failed = sum(1 for item in source_cleanup if item["status"] == "failed")
        sync_deleted = sum(1 for item in sync_pruned if item["status"] == "deleted")
        sync_prune_failed = sum(1 for item in sync_pruned if item["status"] == "failed")
        retryable_cleanup_failed = sum(
            1
            for item in source_cleanup
            if item["status"] == "failed" and "SOURCE_CHANGED" not in str(item.get("error") or "")
        )
        cleanup_deleted = sum(1 for item in source_cleanup if item["status"] == "deleted")
        cleanup_retained = sum(1 for item in source_cleanup if item["status"] == "retained")

        if interrupted:
            outcome = "cancelled"
        elif ambiguous_legs > 0:
            outcome = "needs_reconciliation"
        elif failed_legs > 0 or cleanup_failed > 0 or sync_prune_failed > 0:
            outcome = "partial_failure" if (succeeded_legs + skipped_legs) > 0 else "failed"
        else:
            outcome = "succeeded"

        per_destination: list[dict[str, Any]] = []
        for route in routes:
            dest_id = route["destination_id"]
            d_legs = [leg for leg in legs if leg["destination_id"] == dest_id]
            d_pruned = [item for item in sync_pruned if item["destination_id"] == dest_id]
            per_destination.append(
                {
                    "destination_id": dest_id,
                    "label": route["destination"]["label"],
                    "kind": route["destination"]["kind"],
                    "method": route["method"],
                    "total": len(files),
                    "succeeded": sum(1 for leg in d_legs if leg["status"] == "succeeded"),
                    "skipped_duplicate": sum(1 for leg in d_legs if leg["status"] == "skipped_duplicate"),
                    "failed": sum(1 for leg in d_legs if leg["status"] == "failed"),
                    "ambiguous": sum(1 for leg in d_legs if leg["status"] == "ambiguous"),
                    "sync_deleted": sum(1 for item in d_pruned if item["status"] == "deleted"),
                    "sync_prune_failed": sum(1 for item in d_pruned if item["status"] == "failed"),
                }
            )

        summary_parts = [f"{succeeded_legs} berhasil"]
        if skipped_legs:
            summary_parts.append(f"{skipped_legs} duplikat")
        if failed_legs:
            summary_parts.append(f"{failed_legs} gagal")
        if ambiguous_legs:
            summary_parts.append(f"{ambiguous_legs} ambigu")
        if sync_deleted:
            summary_parts.append(f"{sync_deleted} ekstra dihapus")
        if sync_prune_failed:
            summary_parts.append(f"{sync_prune_failed} gagal hapus ekstra")
        final_message = f"[{mode_tag}] {source_label} → {dest_labels}: {', '.join(summary_parts)}"
        self._log(f"[TRANSFER] Selesai ({outcome}): {final_message}")

        result = {
            "mode": mode,
            "message": final_message,
            "worker": payload.get("worker"),
            "worker_pinned": bool(payload.get("worker_pinned")),
            "outcome": outcome,
            "total": total_legs,
            "succeeded": succeeded_legs + skipped_legs,
            "summary": {
                "total_files": len(files),
                "total_destinations": len(routes),
                "total_legs": total_legs,
                "succeeded_legs": succeeded_legs,
                "skipped_duplicate_legs": skipped_legs,
                "failed_legs": failed_legs,
                "pending_legs": pending_legs,
                "ambiguous_legs": ambiguous_legs,
                "cleanup_deleted": cleanup_deleted,
                "cleanup_retained": cleanup_retained,
                "cleanup_failed": cleanup_failed,
                "sync_deleted": sync_deleted,
                "sync_prune_failed": sync_prune_failed,
            },
            "destinations": per_destination,
            "legs": legs,
            "source_cleanup": source_cleanup,
            "sync_pruned": sync_pruned,
            "staging_cleaned": not staging_dir.exists(),
            "retryable": ambiguous_legs == 0 and (failed_legs > 0 or pending_legs > 0 or retryable_cleanup_failed > 0 or sync_prune_failed > 0),
        }
        self._emit(
            files,
            routes,
            legs,
            source_cleanup,
            phase=outcome,
            message=final_message,
            total_bytes=total_bytes,
            completed_bytes=total_bytes if not interrupted else completed_bytes,
        )
        return result

    def _prune_sync_extras(
        self,
        payload: dict[str, Any],
        files: list[_ExpandedFile],
        routes: list[dict[str, Any]],
        legs: list[dict[str, Any]],
        *,
        source_complete: bool = True,
        dest_completeness: dict[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        """Delete extra destination files inside synced folders after all copies for that destination succeeded."""
        if not source_complete:
            return []
        dir_scopes: list[str] = []
        seen_scopes: set[str] = set()
        source_kind = str((payload.get("source") or {}).get("kind") or "")
        for item in payload.get("items") or []:
            if not isinstance(item, dict) or not item.get("is_dir"):
                continue
            raw_path = str(item.get("path") or "").rstrip("/")
            if source_kind == "workspace":
                base_name = posixpath.basename(raw_path)
            else:
                base_name = str(item.get("name") or "").strip() or posixpath.basename(raw_path)
            norm_base = normalize_relative_path(base_name)
            if norm_base and "/" not in norm_base and norm_base not in seen_scopes:
                seen_scopes.add(norm_base)
                dir_scopes.append(norm_base)
        if not dir_scopes:
            return []

        expected_rel = {normalize_relative_path(file.relative_path) for file in files}
        pruned: list[dict[str, Any]] = []

        for route in routes:
            dest = route["destination"]
            dest_id = route["destination_id"]
            dest_kind = dest["kind"]
            if dest_kind == "telegram":
                continue
            if dest_completeness is not None and not dest_completeness.get(dest_id, True):
                continue
            d_legs = [leg for leg in legs if leg["destination_id"] == dest_id]
            all_dest_ok = len(d_legs) == len(files) and all(
                leg["status"] in {"succeeded", "skipped_duplicate"} for leg in d_legs
            )
            if not all_dest_ok:
                continue

            if dest_kind == "rclone" and self.rclone is not None:
                dst_remote = dest["remote"]
                dst_base = normalize_relative_path(dest.get("path") or "")
                for scope_name in dir_scopes:
                    folder_target = _join_rel(dst_base, scope_name)
                    try:
                        try:
                            entries = self.rclone.list_files(
                                dst_remote, folder_target, recursive=True, allow_missing=True
                            )
                        except TypeError:
                            entries = self.rclone.list_files(dst_remote, folder_target, recursive=True)
                    except Exception as exc:
                        pruned.append(
                            {
                                "destination_id": dest_id,
                                "destination_label": dest["label"],
                                "path": f"{dst_remote}:/{folder_target}",
                                "status": "failed",
                                "error": str(exc),
                            }
                        )
                        continue
                    for entry in entries:
                        if self.is_cancelled():
                            return pruned
                        if entry.get("is_dir"):
                            continue
                        raw_entry_path = normalize_relative_path(entry.get("path") or entry.get("name") or "")
                        if not raw_entry_path:
                            continue
                        if folder_target:
                            if not raw_entry_path.startswith(f"{folder_target}/"):
                                continue
                            full_remote_path = raw_entry_path
                            sub = raw_entry_path[len(folder_target) + 1 :]
                        else:
                            full_remote_path = raw_entry_path
                            sub = raw_entry_path
                        if not sub:
                            continue
                        rel_from_dest = normalize_relative_path(f"{scope_name}/{sub}")
                        if rel_from_dest in expected_rel:
                            continue
                        try:
                            self.rclone.delete_file(dst_remote, full_remote_path)
                            pruned.append(
                                {
                                    "destination_id": dest_id,
                                    "destination_label": dest["label"],
                                    "path": f"{dst_remote}:/{full_remote_path}",
                                    "status": "deleted",
                                    "error": None,
                                }
                            )
                        except Exception as exc:
                            pruned.append(
                                {
                                    "destination_id": dest_id,
                                    "destination_label": dest["label"],
                                    "path": f"{dst_remote}:/{full_remote_path}",
                                    "status": "failed",
                                    "error": str(exc),
                                }
                            )

            elif dest_kind == "workspace":
                try:
                    dst_dir = _safe_workspace_resolve(self.workspace_root, dest["path"])
                except ValueError:
                    continue
                for scope_name in dir_scopes:
                    if self.is_cancelled():
                        return pruned
                    raw_folder = dst_dir / scope_name
                    if raw_folder.is_symlink():
                        continue
                    try:
                        folder_path = _safe_workspace_resolve(self.workspace_root, str(raw_folder))
                    except ValueError:
                        continue
                    if not folder_path.is_relative_to(dst_dir):
                        continue
                    if not folder_path.exists() or not folder_path.is_dir():
                        continue
                    if is_protected_workspace_path(folder_path, self.workspace_root):
                        continue
                    for child in sorted(folder_path.rglob("*")):
                        if self.is_cancelled():
                            return pruned
                        if child.is_symlink() or not child.is_file():
                            continue
                        rel_from_dest = normalize_relative_path(child.relative_to(dst_dir).as_posix())
                        if rel_from_dest in expected_rel:
                            continue
                        try:
                            child.unlink()
                            pruned.append(
                                {
                                    "destination_id": dest_id,
                                    "destination_label": dest["label"],
                                    "path": f"/workspace/{child.relative_to(self.workspace_root).as_posix()}",
                                    "status": "deleted",
                                    "error": None,
                                }
                            )
                        except OSError as exc:
                            pruned.append(
                                {
                                    "destination_id": dest_id,
                                    "destination_label": dest["label"],
                                    "path": f"/workspace/{child.relative_to(self.workspace_root).as_posix()}",
                                    "status": "failed",
                                    "error": str(exc),
                                }
                            )
                    # Clean up empty subdirectories inside synced workspace folder bottom-up
                    for subdir in sorted(
                        (p for p in folder_path.rglob("*") if p.is_dir() and not p.is_symlink()),
                        key=lambda p: len(p.parts),
                        reverse=True,
                    ):
                        try:
                            if not any(subdir.iterdir()):
                                subdir.rmdir()
                        except OSError:
                            pass
        return pruned

    def _emit(
        self,
        files: list[_ExpandedFile],
        routes: list[dict[str, Any]],
        legs: list[dict[str, Any]],
        source_cleanup: list[dict[str, Any]],
        *,
        phase: str,
        message: str = "",
        current_item: dict[str, Any] | None = None,
        transfer: dict[str, Any] | None = None,
        active_items: list[dict[str, Any]] | None = None,
        recent_errors: list[dict[str, Any]] | None = None,
        total_bytes: int = 0,
        completed_bytes: int = 0,
    ) -> None:
        if not callable(self.emit_progress):
            return
        total_legs = len(files) * len(routes)
        succeeded_legs = sum(1 for leg in legs if leg["status"] == "succeeded")
        skipped_legs = sum(1 for leg in legs if leg["status"] == "skipped_duplicate")
        failed_legs = sum(1 for leg in legs if leg["status"] == "failed")
        ambiguous_legs = sum(1 for leg in legs if leg["status"] == "ambiguous")
        done_legs = succeeded_legs + skipped_legs
        processed_legs = done_legs + failed_legs + ambiguous_legs
        if total_bytes > 0:
            overall_percent = min(100.0, max(0.0, round(completed_bytes * 100.0 / total_bytes, 1)))
        elif total_legs > 0:
            overall_percent = min(100.0, max(0.0, round(processed_legs * 100.0 / total_legs, 1)))
        else:
            overall_percent = None
        payload: dict[str, Any] = {
            "phase": phase,
            "message": message or f"Transfer Storage ({phase})",
            "overall": {
                "current": processed_legs,
                "total": total_legs,
                "percent": overall_percent,
                "unit": "file",
            },
            "counters": {
                "succeeded": succeeded_legs,
                "failed": failed_legs,
                "skipped": skipped_legs,
                "ambiguous": ambiguous_legs,
            },
            "transfer": transfer
            or {
                "bytes_current": completed_bytes,
                "bytes_total": total_bytes,
            },
            "indeterminate": overall_percent is None,
            "storage_transfer": {
                "total_files": len(files),
                "total_destinations": len(routes),
                "total_legs": total_legs,
                "completed_legs": done_legs,
                "failed_legs": failed_legs,
                "ambiguous_legs": ambiguous_legs,
                "cleanup_deleted": sum(1 for item in source_cleanup if item["status"] == "deleted"),
                "cleanup_failed": sum(1 for item in source_cleanup if item["status"] == "failed"),
            },
        }
        if current_item:
            payload["item"] = current_item
        if active_items is not None:
            payload["active_items"] = active_items
        if recent_errors:
            payload["recent_errors"] = recent_errors
            payload["storage_transfer"]["recent_errors"] = recent_errors
        self.emit_progress(payload)
