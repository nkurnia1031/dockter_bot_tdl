from __future__ import annotations

import mimetypes
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from pathlib import (
    Path,
    PurePosixPath,
)
from tme3bot.progress_reporter import (
    ProgressReporter,
)
from tme3bot.media import has_downloadable_media
from tme3bot.tdl import (
    TDLCommandError,
    TDLStalledError,
    TDLTransferStalledError,
    tdl_session_denial_code,
    tdl_upload_no_progress_bytes,
    tdl_write_denial_code,
)
from tme3bot.rclone import (
    RCLONE_RATE_LIMITED_CODE,
    RcloneError,
    RcloneRunner,
    list_rclone_remotes,
)
from tme3bot.channel_ref import channel_chat_id
from tme3bot.storage_catalog import (
    build_storage_caption,
)
from tme3bot.storage_sync import parse_storage_export
from tme3bot.worker.quick_export import (
    QuickModeError,
)
from tme3bot.worker.telegram_upload_verification import (
    TELEGRAM_UPLOAD_VERIFICATION_METHOD,
    TelegramUploadBatchVerifier,
)
import posixpath

from tme3bot.storage_preflight import (
    InventoryItem,
    InventorySnapshot,
    PreflightDecision,
    PreflightPlan,
    exact_workspace_target_check,
    normalize_relative_path,
    plan_inventory_preflight,
    scan_workspace_inventory,
)
from typing import (
    Any,
)

from tme3bot.workspace_permissions import ensure_workspace_permissions

from .executor_support import (
    LOGGER,
    JobOwnerCommandCallback,
    _has_transfer_telemetry,
    storage_logical_folder,
    storage_relative_folders,
)

class _StorageDownloadFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        self.code = str(code or "STORAGE_DOWNLOAD_FAILED").strip().upper()
        super().__init__(message)


def _storage_upload_target_path(root: Path, path: Path, preserve_structure: bool) -> str:
    """Return the destination-relative file path used for duplicate checks."""
    _, relative_parent = storage_logical_folder(root, path, "", preserve_structure)
    return PurePosixPath(relative_parent, path.name).as_posix()


class StorageExecutorMixin:

    def _telegram_upload_target_inventory(
        self,
        payload: dict[str, Any],
        *,
        preserve_structure: bool,
    ) -> tuple[InventorySnapshot, Any | None, bool]:
        """Build current Telegram target inventory from live adapter/reader + catalog metadata."""
        base_folder = normalize_relative_path(
            str(payload.get("destination_folder_path") or payload.get("folder") or "")
        )
        folder_id = payload.get("destination_folder_id")
        items_by_path: dict[str, InventoryItem] = {}
        complete = True
        error: str | None = None
        has_live_source = False
        exact_check = None

        raw_injected = payload.get("_telegram_target_inventory")
        if isinstance(raw_injected, dict):
            has_live_source = True
            complete = bool(raw_injected.get("complete", True))
            error = raw_injected.get("error")
            for entry in raw_injected.get("items") or []:
                if not isinstance(entry, dict):
                    continue
                rel = normalize_relative_path(
                    str(entry.get("relative_path") or entry.get("rel_path") or entry.get("name") or "")
                )
                if not rel:
                    continue
                kind = "dir" if str(entry.get("kind") or "file").strip().lower() in {"dir", "folder"} or entry.get("is_dir") else "file"
                raw_size = entry.get("size", entry.get("file_size"))
                size = int(raw_size) if kind == "file" and isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                items_by_path[rel] = InventoryItem(
                    rel_path=rel,
                    name=str(entry.get("name") or posixpath.basename(rel)),
                    kind=kind,
                    size=size,
                )

        adapter = getattr(self, "_storage_transfer_telegram_adapter", None)
        if adapter is not None:
            has_live_source = True
            try:
                listed = adapter.list_folder_items(
                    folder_id=folder_id,
                    folder_path=base_folder,
                    recursive=bool(preserve_structure),
                )
                for entry in listed or []:
                    if not isinstance(entry, dict):
                        continue
                    entry_folder = normalize_relative_path(str(entry.get("folder_path") or entry.get("folder") or ""))
                    name = str(entry.get("display_name") or entry.get("name") or "").strip()
                    if not name:
                        continue
                    if not preserve_structure:
                        rel_folder = ""
                    elif base_folder:
                        if entry_folder == base_folder:
                            rel_folder = ""
                        elif entry_folder.startswith(f"{base_folder}/"):
                            rel_folder = entry_folder[len(base_folder) + 1 :]
                        else:
                            continue
                    else:
                        rel_folder = entry_folder
                    rel = normalize_relative_path(f"{rel_folder}/{name}" if rel_folder else name)
                    if not rel:
                        continue
                    if rel_folder:
                        parts = rel_folder.split("/")
                        for i in range(1, len(parts) + 1):
                            dir_rel = "/".join(parts[:i])
                            items_by_path.setdefault(
                                dir_rel,
                                InventoryItem(rel_path=dir_rel, name=parts[i - 1], kind="dir"),
                            )
                    kind = "dir" if str(entry.get("kind") or "file").strip().lower() in {"dir", "folder"} or entry.get("is_dir") else "file"
                    raw_size = entry.get("size", entry.get("file_size"))
                    size = int(raw_size) if kind == "file" and isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                    items_by_path[rel] = InventoryItem(rel_path=rel, name=name, kind=kind, size=size)
            except Exception as exc:
                complete = False
                error = str(exc)

            def _adapter_exact_check(rel_path: str) -> InventoryItem | None:
                clean_rel = normalize_relative_path(rel_path)
                parent_rel = posixpath.dirname(clean_rel)
                target_name = posixpath.basename(clean_rel)
                full_folder = (
                    f"{base_folder}/{parent_rel}" if base_folder and parent_rel else (base_folder or parent_rel)
                )
                found = adapter.find_existing_item(folder_path=full_folder, display_name=target_name)
                if found is None:
                    return None
                raw_size = found.get("size", found.get("file_size"))
                size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                return InventoryItem(rel_path=clean_rel, name=target_name, kind="file", size=size)

            exact_check = _adapter_exact_check

        raw_exact_override = getattr(self, "_telegram_exact_target_check", None)
        if callable(raw_exact_override):
            exact_check = raw_exact_override

        raw_items = payload.get("_existing_storage_target_items")
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                rel = normalize_relative_path(str(entry.get("relative_path") or entry.get("name") or ""))
                if not rel or rel in items_by_path:
                    continue
                raw_size = entry.get("size", entry.get("file_size"))
                size = int(raw_size) if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0 else None
                items_by_path[rel] = InventoryItem(
                    rel_path=rel,
                    name=str(entry.get("name") or posixpath.basename(rel)),
                    kind="file",
                    size=size,
                )

        has_legacy_paths = False
        for raw_path in payload.get("_existing_storage_target_paths") or []:
            if not isinstance(raw_path, str):
                continue
            rel = normalize_relative_path(raw_path)
            if not rel:
                continue
            has_legacy_paths = True
            if rel not in items_by_path:
                items_by_path[rel] = InventoryItem(
                    rel_path=rel,
                    name=posixpath.basename(rel),
                    kind="file",
                    size=None,
                )

        legacy_unknown_size_skip = has_legacy_paths and not has_live_source
        return (
            InventorySnapshot(items=list(items_by_path.values()), complete=complete, error=error),
            exact_check,
            legacy_unknown_size_skip,
        )

    def _plan_telegram_upload_preflight(
        self,
        *,
        payload: dict[str, Any],
        files: list[Path],
        file_sizes: dict[Path, int],
        root: Path,
        preserve_structure: bool,
    ) -> tuple[PreflightPlan, dict[Path, PreflightDecision]]:
        source_items: list[InventoryItem] = []
        if preserve_structure:
            for rel_dir in storage_relative_folders(root):
                clean_dir = normalize_relative_path(rel_dir)
                if clean_dir:
                    source_items.append(
                        InventoryItem(
                            rel_path=clean_dir,
                            name=posixpath.basename(clean_dir),
                            kind="dir",
                        )
                    )
        for path in files:
            rel = _storage_upload_target_path(root, path, preserve_structure)
            source_items.append(
                InventoryItem(
                    rel_path=rel,
                    name=path.name,
                    kind="file",
                    size=file_sizes[path],
                    metadata={"workspace_path": path},
                )
            )

        target_snapshot, exact_check, legacy_unknown_size_skip = self._telegram_upload_target_inventory(
            payload,
            preserve_structure=preserve_structure,
        )
        raw_plan = plan_inventory_preflight(
            source_items,
            target_snapshot,
            mode="upload",
            exact_target_check=exact_check,
            legacy_unknown_size_skip=legacy_unknown_size_skip,
        )
        normalized_decisions: list[PreflightDecision] = []
        by_path: dict[Path, PreflightDecision] = {}
        for decision in raw_plan.decisions:
            if decision.source.kind == "file":
                if decision.action == "rename" and decision.matched_target is None:
                    decision = PreflightDecision(
                        source=decision.source,
                        action="skip",
                        target_rel_path=decision.source.rel_path,
                        reason_code="STORAGE_TARGET_EXISTS",
                        reason="File dengan nama ini sudah ada di folder tujuan; file dilewati tanpa menimpa.",
                        matched_target=None,
                        size_verified=False,
                    )
                ws_path = decision.source.metadata.get("workspace_path")
                if isinstance(ws_path, Path):
                    by_path[ws_path] = decision
            normalized_decisions.append(decision)
        return (
            PreflightPlan(
                decisions=normalized_decisions,
                source_complete=raw_plan.source_complete,
                target_complete=raw_plan.target_complete,
                extra_target_paths=raw_plan.extra_target_paths,
            ),
            by_path,
        )

    def _storage_upload_verifier(self, job_id: str) -> TelegramUploadBatchVerifier:
        factory = getattr(self, "_telegram_upload_verifier", None)
        if callable(factory):
            return factory(job_id)
        return TelegramUploadBatchVerifier.for_profile_manager(self.profile_manager)

    def _job_cancelled(self, job_id: str) -> bool:
        """Fallback for focused mixin harnesses; the full executor adds fencing."""
        requested = getattr(self, "_cancel_requested", set())
        lock = getattr(self, "_lock", None)
        if lock is None:
            return str(job_id) in requested
        with lock:
            return str(job_id) in requested

    @staticmethod
    def _storage_reconcile_has_content(message: dict[str, Any]) -> bool:
        """Check that a time-range export row contains enough message data."""
        content_keys = {
            "caption", "content", "file_name", "filename", "original_name",
            "message", "text",
        }
        found = False

        def visit(value: Any) -> None:
            nonlocal found
            if isinstance(value, dict):
                for key, child in value.items():
                    if str(key).lower() in content_keys:
                        found = True
                        if isinstance(child, (dict, list)):
                            visit(child)
                    elif isinstance(child, (dict, list)):
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, (dict, list)):
                        visit(child)

        visit(message)
        return found

    @staticmethod
    def _storage_reconcile_file_names(message: dict[str, Any]) -> list[str]:
        """Return exact Telegram filenames from a time-range export row."""
        name_keys = {"file_name", "filename", "original_name"}
        caption_keys = {"caption", "content", "message", "text"}
        names: list[str] = []

        def visit(value: Any) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    selected_key = str(key).lower()
                    if selected_key in name_keys and isinstance(child, str):
                        normalized = child.strip().replace("\\", "/").rsplit("/", 1)[-1]
                        if normalized:
                            names.append(normalized)
                    elif selected_key in caption_keys and isinstance(child, str):
                        for line in child.splitlines():
                            prefix = "📄 Name:"
                            if line.strip().startswith(prefix):
                                normalized = line.strip()[len(prefix):].strip()
                                if normalized and normalized != "-":
                                    names.append(normalized)
                    if isinstance(child, (dict, list)):
                        visit(child)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, (dict, list)):
                        visit(child)

        visit(message)
        return names

    def _storage_reconcile(
        self,
        command: dict[str, Any],
        *,
        upload_item_callback=None,
    ) -> dict[str, Any]:
        """Check ambiguous upload filenames in the job's time range."""
        del upload_item_callback
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        source_job_id = str(payload.get("source_job_id") or "").strip()
        raw_items = payload.get("_storage_reconcile_items")
        submitted_items = raw_items if isinstance(raw_items, list) else []
        store = getattr(self, "command_store", None)
        load_source = getattr(store, "storage_upload_items_for_job", None)
        source = load_source(source_job_id) if callable(load_source) else None
        source_items = source.get("items") if isinstance(source, dict) else None
        source_by_path = {
            str(item.get("path") or ""): item
            for item in source_items or []
            if isinstance(item, dict)
        }
        provider = str(
            payload.get("_storage_reconcile_provider") or payload.get("provider") or "telegram"
        ).strip().lower()
        if provider not in {"telegram", "rclone"}:
            raise ValueError("STORAGE_RECONCILIATION_PROVIDER_INVALID")
        try:
            start_timestamp = int(payload.get("start_timestamp"))
            end_timestamp = int(payload.get("end_timestamp"))
        except (TypeError, ValueError):
            raise ValueError("STORAGE_RECONCILIATION_RANGE_INVALID") from None
        if start_timestamp < 0 or end_timestamp < start_timestamp:
            raise ValueError("STORAGE_RECONCILIATION_RANGE_INVALID")

        candidates: list[dict[str, Any]] = []
        outputs: dict[int, dict[str, Any]] = {}
        for raw in submitted_items:
            if not isinstance(raw, dict):
                continue
            try:
                index = int(raw.get("index"))
            except (TypeError, ValueError):
                continue
            path = str(raw.get("path") or "")
            checkpoint = source_by_path.get(path)
            profile = str(raw.get("profile") or "").strip().lower()
            name = str(raw.get("name") or (checkpoint or {}).get("name") or "File")[:255]
            target_path = ""
            if provider == "rclone":
                saved_upload = (
                    checkpoint.get("uploaded_item")
                    if isinstance(checkpoint, dict)
                    else None
                )
                saved_upload = saved_upload if isinstance(saved_upload, dict) else {}
                target_path = str(saved_upload.get("target_path") or "")
                requested_target = str(raw.get("target_path") or "")
                remote_parts = PurePosixPath(target_path)
                identity = saved_upload.get("source_identity")
                if (
                    checkpoint is None
                    or saved_upload.get("provider") != "rclone"
                    or not isinstance(identity, dict)
                    or set(identity) != {"device", "inode", "size", "mtime_ns"}
                    or not target_path
                    or remote_parts.is_absolute()
                    or any(part in {"", ".", ".."} for part in remote_parts.parts)
                    or remote_parts.as_posix() != target_path
                    or (requested_target and requested_target != target_path)
                ):
                    target_path = ""
            if (
                not source_job_id
                or not path
                or (checkpoint or {}).get("status") != "needs_reconciliation"
                or not name.strip()
                or name == "File"
                or (provider == "rclone" and not target_path)
            ):
                outputs[index] = {
                    "index": index,
                    "name": name,
                    "profile": profile,
                    "status": "needs_reconciliation",
                    "match_count": 0,
                    "retryable": False,
                    "error_code": "STORAGE_RECONCILIATION_CHECKPOINT_UNAVAILABLE",
                    "error": "Nama file upload tidak tersedia pada checkpoint; hasil tetap ambigu.",
                }
                continue
            candidate = {
                "index": index,
                "path": path,
                "name": name,
                "profile": profile,
            }
            if provider == "rclone":
                candidate["target_path"] = target_path
                candidate["source_identity"] = saved_upload["source_identity"]
                candidate["source_command_id"] = str(source.get("command_id") or "")
                candidate["source_attempt"] = int(checkpoint.get("attempt") or 0)
                candidate["source_item"] = checkpoint
            candidates.append(candidate)

        requested_profiles = payload.get("_tdl_sender_profiles")
        requested_profiles = {
            str(item).strip().lower()
            for item in requested_profiles
            if str(item).strip()
        } if isinstance(requested_profiles, list) else set()
        reporter = ProgressReporter(self.publisher, str(command["job_id"]))
        reporter.report(
            phase="reconciling",
            message=(
                "Memeriksa nama file pada rentang waktu job"
                if provider == "telegram"
                else "Menyiapkan pemeriksaan file pada tujuan rclone"
            ),
            overall={"current": 0, "total": len(submitted_items), "unit": "files"},
            counters={"succeeded": 0, "retryable": 0, "ambiguous": len(submitted_items)},
            force=True,
        )
        if payload.get("_tdl_sender_profiles_use_worker_inventory") is True:
            list_profiles = getattr(self.profile_manager, "list_profiles", None)
            raw_profiles = list_profiles() if callable(list_profiles) else []
            candidate_profiles = list(dict.fromkeys(
                str(item).strip().lower()
                for item in raw_profiles
                if str(item).strip()
            ))
        else:
            candidate_profiles = list(dict.fromkeys(
                [item["profile"] for item in candidates]
                + [str(item).strip().lower() for item in requested_profiles]
            ))
        if provider == "rclone":
            return self._storage_reconcile_rclone(
                command,
                payload,
                candidates,
                outputs,
                submitted_items,
            )
        target_chat = str(payload.get("tdl_access_target") or "").strip()
        if not target_chat:
            raise ValueError("TDL_ACCESS_TARGET_UNAVAILABLE")
        messages = None
        error_code = "STORAGE_RECONCILIATION_SESSION_UNAVAILABLE"
        for profile in candidate_profiles:
            if self._job_cancelled(str(command.get("job_id") or "")):
                break
            try:
                runtime = self.profile_manager.runtime(profile)
                client = runtime.upload_tdl_client
                with runtime.upload_operation_lock:
                    with tempfile.TemporaryDirectory(prefix="storage-reconcile-") as raw_dir:
                        export_path = Path(raw_dir) / "messages.json"
                        callback = getattr(client, "command_callback", None)
                        try:
                            # The job result contains a safe summary only;
                            # suppress command snapshots that include the temp path.
                            if hasattr(client, "command_callback"):
                                client.command_callback = JobOwnerCommandCallback(
                                    str(command.get("job_id") or "")
                                )
                            exported = client.export_messages_by_time(
                                target_chat,
                                start_timestamp,
                                end_timestamp,
                                export_path,
                                with_content=True,
                            )
                        finally:
                            if hasattr(client, "command_callback"):
                                client.command_callback = callback
                candidate_messages = getattr(exported, "messages", None)
                if not isinstance(candidate_messages, list) or any(
                    not isinstance(message, dict)
                    or not self._storage_reconcile_has_content(message)
                    or (
                        has_downloadable_media(message)
                        and not self._storage_reconcile_file_names(message)
                    )
                    for message in candidate_messages
                ):
                    raise ValueError("incomplete export")
                messages = candidate_messages
                error_code = ""
                break
            except Exception:
                # A failed, timed-out, or incomplete export cannot prove
                # absence, so continue to another verified lane if available.
                error_code = "STORAGE_RECONCILIATION_EXPORT_INCOMPLETE"

        if messages is None:
            message_text = {
                "STORAGE_RECONCILIATION_SESSION_CHANGED":
                    "Sesi lane Upload berubah sejak job dibuat; hasil tetap ambigu.",
                "STORAGE_RECONCILIATION_SESSION_UNAVAILABLE":
                    "Lane Upload tidak memiliki snapshot sesi yang dapat diverifikasi.",
                "STORAGE_RECONCILIATION_EXPORT_INCOMPLETE":
                    "Ekspor waktu tidak lengkap atau gagal; hasil tetap ambigu.",
            }.get(error_code, "Hasil tetap ambigu dan tidak aman untuk Retry.")
            for item in candidates:
                outputs[item["index"]] = {
                    "index": item["index"], "name": item["name"],
                    "profile": item["profile"], "status": "needs_reconciliation",
                    "match_count": 0, "retryable": False,
                    "error_code": error_code, "error": message_text,
                }
        else:
            filename_counts: dict[str, int] = {}
            for message in messages:
                for value in set(self._storage_reconcile_file_names(message)):
                    filename_counts[value] = filename_counts.get(value, 0) + 1
            grouped_candidates: dict[str, list[dict[str, Any]]] = {}
            for item in candidates:
                grouped_candidates.setdefault(item["name"], []).append(item)
            for file_name, matching_items in grouped_candidates.items():
                match_count = filename_counts.get(file_name, 0)
                if match_count == 0:
                    status, retryable = "failed", True
                    code = "STORAGE_UPLOAD_NOT_FOUND"
                    error = "Nama file tidak ditemukan pada rentang waktu job; file aman untuk Retry."
                elif match_count == len(matching_items):
                    status, retryable = "succeeded", False
                    code = ""
                    error = "Nama file ditemukan pada rentang waktu job; file tidak akan dikirim ulang."
                else:
                    status, retryable = "needs_reconciliation", False
                    code = "STORAGE_UPLOAD_DUPLICATE_FILENAME_AMBIGUOUS"
                    error = "Jumlah nama file cocok tidak sama dengan jumlah file ambigu pada job."
                for item in matching_items:
                    outputs[item["index"]] = {
                        "index": item["index"], "name": item["name"],
                        "profile": item["profile"], "status": status,
                        "match_count": match_count, "retryable": retryable,
                        "error_code": code, "error": error,
                    }

        for raw in submitted_items:
            if not isinstance(raw, dict):
                continue
            try:
                index = int(raw.get("index"))
            except (TypeError, ValueError):
                continue
            if index not in outputs:
                outputs[index] = {
                    "index": index,
                    "name": str(raw.get("name") or "File")[:255],
                    "profile": str(raw.get("profile") or "").strip().lower(),
                    "status": "needs_reconciliation",
                    "match_count": 0,
                    "retryable": False,
                    "error_code": "STORAGE_RECONCILIATION_INTERRUPTED",
                    "error": "Pemeriksaan terhenti sebelum file dapat dipastikan.",
                }
        results = [outputs[key] for key in sorted(outputs)]
        resolved = all(item["status"] in {"succeeded", "failed"} for item in results)
        succeeded = sum(item["status"] == "succeeded" for item in results)
        retryable = sum(item["retryable"] is True for item in results)
        unresolved = sum(item["status"] == "needs_reconciliation" for item in results)
        outcome = "succeeded" if resolved else "needs_reconciliation"
        reporter.report(
            phase=outcome,
            message="Pemeriksaan nama file selesai" if resolved else "Sebagian file tetap ambigu",
            overall={"current": len(results), "total": len(submitted_items), "unit": "files"},
            counters={"succeeded": succeeded, "retryable": retryable, "ambiguous": unresolved},
            force=True,
        )
        return {
            "outcome": outcome,
            "source_job_id": source_job_id,
            "total": len(results),
            "succeeded": succeeded,
            "retryable": retryable,
            "ambiguous": unresolved,
            "items": results,
        }

    def _storage_reconcile_rclone(
        self,
        command: dict[str, Any],
        payload: dict[str, Any],
        candidates: list[dict[str, Any]],
        outputs: dict[int, dict[str, Any]],
        submitted_items: list[Any],
    ) -> dict[str, Any]:
        """Verify ambiguous Rclone targets by exact path and size, never re-upload."""
        job_id = str(command.get("job_id") or "")
        source_job_id = str(payload.get("source_job_id") or "").strip()
        preparation_error = False
        reporter = ProgressReporter(self.publisher, job_id)
        reporter.report(
            phase="reconciling",
            message="Memeriksa ukuran file pada tujuan rclone tanpa mengunggah ulang",
            overall={"current": 0, "total": len(submitted_items), "unit": "files"},
            counters={"succeeded": 0, "retryable": 0, "ambiguous": len(submitted_items)},
            force=True,
        )
        try:
            root = self._workspace_path(str(payload.get("folder_path") or ""))
            workspace = self._quick_workspace(self.config).resolve()
            root = root.resolve()
            root.relative_to(workspace)
            destination = str(payload.get("rclone_destination") or "").strip()
            config_path = Path(
                getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
            ).resolve()
            config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        except (OSError, TypeError, ValueError):
            preparation_error = True
            root = None
            workspace = None
            destination = ""
            config_path = Path("/nonexistent/rclone.conf")
            config_root = Path("/nonexistent")

        valid: list[dict[str, Any]] = []
        paths: list[Path] = []
        remote_names: list[str] = []
        if root is not None and workspace is not None and root.is_dir() and destination:
            for item in candidates:
                relative = str(item.get("path") or "")
                parts = relative.split("/")
                source = root.joinpath(*parts)
                try:
                    source.resolve(strict=True).relative_to(root)
                    source.resolve(strict=True).relative_to(workspace)
                except (OSError, ValueError):
                    source = None
                identity = item.get("source_identity")
                if (
                    source is None
                    or source.is_symlink()
                    or not source.is_file()
                    or not isinstance(identity, dict)
                    or not self._same_storage_source(source, identity)
                ):
                    outputs[int(item["index"])] = {
                        "index": int(item["index"]),
                        "name": str(item["name"]),
                        "target_path": str(item["target_path"]),
                        "profile": str(item.get("profile") or ""),
                        "status": "needs_reconciliation",
                        "match_count": 0,
                        "retryable": False,
                        "error_code": "STORAGE_SOURCE_CHANGED",
                        "error": "File sumber berubah atau tidak tersedia; tujuan tidak dapat dicocokkan dengan aman.",
                    }
                    continue
                valid.append(item)
                paths.append(source)
                remote_names.append(str(item["target_path"]))
        else:
            preparation_error = True
            for item in candidates:
                outputs[int(item["index"])] = {
                    "index": int(item["index"]),
                    "name": str(item["name"]),
                    "target_path": str(item["target_path"]),
                    "profile": str(item.get("profile") or ""),
                    "status": "needs_reconciliation",
                    "match_count": 0,
                    "retryable": False,
                    "error_code": "RCLONE_VERIFY_UNAVAILABLE",
                    "error": "Worker tidak dapat menyiapkan pemeriksaan tujuan rclone; sumber dipertahankan.",
                }

        verification: dict[str, Any] = {"files": [], "missing": [], "errors": []}
        verification_error = preparation_error
        if valid:
            try:
                runner = RcloneRunner(
                    log_callback=self._append_job_log,
                    command_callback=self._command_callback(runtime="rclone_storage_reconcile"),
                    stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
                )
                relative_paths = [str(item.get("path") or "") for item in valid]
                target_prefixes: list[str] = []
                batch_compatible = True
                for relative, target in zip(relative_paths, remote_names):
                    normalized_target = str(target).strip("/")
                    if normalized_target == relative:
                        target_prefixes.append("")
                    elif normalized_target.endswith("/" + relative):
                        target_prefixes.append(normalized_target[: -(len(relative) + 1)])
                    else:
                        batch_compatible = False
                        break
                if batch_compatible and len(set(target_prefixes)) == 1:
                    with tempfile.TemporaryDirectory(
                        prefix="storage-rclone-reconcile-", dir=workspace
                    ) as temp_dir:
                        file_list = Path(temp_dir) / "verify-files-from0.bin"
                        file_list.write_bytes(
                            b"\0".join(os.fsencode(path) for path in relative_paths) + b"\0"
                        )
                        remote_target, _ = runner._remote_path(destination, target_prefixes[0])
                        batch = runner.verify_folder_files(
                            root,
                            remote_target,
                            config_path,
                            workspace_root=workspace,
                            config_root=config_root,
                            files_from0=file_list,
                            expected_paths=relative_paths,
                        )
                    verified = set(batch.get("verified") or [])
                    missing = set(batch.get("missing") or [])
                    different = set(batch.get("different") or [])
                    errors = set(batch.get("errors") or [])
                    verification = {
                        "files": [
                            str(item["target_path"])
                            for item in valid
                            if str(item.get("path") or "") in verified
                        ],
                        "missing": [
                            {"name": str(item["target_path"]), "error": "File belum ditemukan di tujuan."}
                            for item in valid
                            if str(item.get("path") or "") in missing
                        ],
                        "errors": [
                            {"name": str(item["target_path"]), "error": "Ukuran berbeda atau hasil check tidak lengkap."}
                            for item in valid
                            if str(item.get("path") or "") in different | errors
                        ],
                    }
                else:
                    verification = runner.verify_files(
                        paths,
                        destination,
                        config_path,
                        workspace_root=workspace,
                        config_root=config_root,
                        remote_names=remote_names,
                    )
            except Exception:
                LOGGER.warning("Could not verify rclone Storage reconciliation for %s", job_id, exc_info=True)
                verification_error = True

        if not isinstance(verification, dict):
            verification = {"files": [], "missing": [], "errors": []}
            verification_error = True

        found = {
            str(item)
            for item in verification.get("files", [])
        } if isinstance(verification, dict) else set()
        missing_by_name = {
            str(item.get("name") or ""): str(item.get("error") or "")
            for item in verification.get("missing", [])
            if isinstance(item, dict)
        } if isinstance(verification, dict) else {}
        error_names = {
            str(item.get("name") or "")
            for item in verification.get("errors", [])
            if isinstance(item, dict)
        } if isinstance(verification, dict) else set()

        for item in valid:
            index = int(item["index"])
            target_path = str(item["target_path"])
            if not verification_error and target_path in found:
                state = "succeeded"
                retryable = False
                code = ""
                message = "Nama dan ukuran file cocok di tujuan rclone; upload tidak diulang."
                match_count = 1
            elif not verification_error and target_path in missing_by_name and "belum ditemukan" in missing_by_name[target_path].casefold():
                state = "failed"
                retryable = True
                code = "RCLONE_UPLOAD_NOT_FOUND"
                message = "File tidak ditemukan pada path tujuan rclone; file aman untuk Retry."
                match_count = 0
            else:
                state = "needs_reconciliation"
                retryable = False
                code = (
                    "RCLONE_VERIFY_UNAVAILABLE"
                    if verification_error or target_path in error_names
                    else "RCLONE_UPLOAD_SIZE_MISMATCH"
                )
                message = (
                    "Rclone belum dapat membuktikan file di tujuan; sumber dipertahankan."
                    if code == "RCLONE_VERIFY_UNAVAILABLE"
                    else "Path ditemukan dengan ukuran berbeda atau hasil tidak lengkap; sumber dipertahankan."
                )
                match_count = 0
            outputs[index] = {
                "index": index,
                "name": str(item["name"]),
                "target_path": target_path,
                "profile": str(item.get("profile") or ""),
                "status": state,
                "match_count": match_count,
                "retryable": retryable,
                "error_code": code,
                "error": message,
            }
            if state == "succeeded":
                store = getattr(self, "command_store", None)
                persist = getattr(store, "record_storage_upload_item", None)
                source_command_id = str(item.get("source_command_id") or "")
                source_item = item.get("source_item")
                saved_upload = (
                    source_item.get("uploaded_item")
                    if isinstance(source_item, dict)
                    else None
                )
                if callable(persist) and source_command_id and isinstance(saved_upload, dict):
                    transfer_mode = str(
                        payload.get("transfer_mode")
                        or saved_upload.get("transfer_mode")
                        or "copy"
                    ).strip().lower()
                    updated_upload = {
                        **saved_upload,
                        "status": "succeeded",
                        "upload_status": "succeeded",
                        "error_code": "",
                        "error": "",
                        "cleanup_status": (
                            "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                        ),
                    }
                    try:
                        persist(
                            source_command_id,
                            str(item.get("path") or ""),
                            file_name=str(item.get("name") or "File"),
                            status="succeeded",
                            attempt=int(item.get("source_attempt") or 0),
                            retryable=False,
                            result_item=updated_upload,
                        )
                    except Exception:
                        LOGGER.warning(
                            "Could not persist rclone reconciliation checkpoint for %s",
                            job_id,
                            exc_info=True,
                        )

        for raw in submitted_items:
            if not isinstance(raw, dict):
                continue
            try:
                index = int(raw.get("index"))
            except (TypeError, ValueError):
                continue
            if index not in outputs:
                outputs[index] = {
                    "index": index,
                    "name": str(raw.get("name") or "File")[:255],
                    "target_path": str(raw.get("target_path") or ""),
                    "status": "needs_reconciliation",
                    "match_count": 0,
                    "retryable": False,
                    "error_code": "STORAGE_RECONCILIATION_INTERRUPTED",
                    "error": "Pemeriksaan terhenti sebelum file dapat dipastikan.",
                }
        results = [outputs[key] for key in sorted(outputs)]
        resolved = all(item["status"] in {"succeeded", "failed"} for item in results)
        succeeded = sum(item["status"] == "succeeded" for item in results)
        retryable = sum(item["retryable"] is True for item in results)
        unresolved = sum(item["status"] == "needs_reconciliation" for item in results)
        outcome = "succeeded" if resolved else "needs_reconciliation"
        reporter.report(
            phase=outcome,
            message="Pemeriksaan rclone selesai" if resolved else "Sebagian file tetap ambigu",
            overall={"current": len(results), "total": len(submitted_items), "unit": "files"},
            counters={"succeeded": succeeded, "retryable": retryable, "ambiguous": unresolved},
            force=True,
        )
        return {
            "outcome": outcome,
            "provider": "rclone",
            "source_job_id": source_job_id,
            "total": len(results),
            "succeeded": succeeded,
            "retryable": retryable,
            "ambiguous": unresolved,
            "items": results,
        }

    @contextmanager
    def _storage_upload_lane_locks(self, runtimes):
        """Hold every fallback Upload lane in a stable order for one batch."""
        with ExitStack() as stack:
            for profile in sorted(runtimes):
                stack.enter_context(runtimes[profile].upload_operation_lock)
            yield

    @contextmanager
    def _capture_storage_upload_output(self, runtimes):
        """Capture TDL output from every eligible sender lane during fallback."""
        with ExitStack() as stack:
            for profile in sorted(runtimes):
                stack.enter_context(
                    self._capture_tdl_output(
                        runtimes[profile].upload_tdl_client,
                        command_callback=self._command_callback(
                            profile=profile, runtime="upload"
                        ),
                    )
                )
            yield

    def _rclone_upload_files(
        self,
        command: dict[str, Any],
        files: list[Path],
        destination: str,
        reporter: ProgressReporter,
        remote_names: list[str] | None = None,
    ) -> dict[str, object]:
        """Upload workspace files through the worker-local rclone config."""
        job_id = str(command["job_id"])
        workspace = self._quick_workspace(self.config)
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        try:
            file_sizes = [int(path.stat().st_size) for path in files]
        except OSError:
            file_sizes = []
        total_bytes = sum(file_sizes) if len(file_sizes) == len(files) else None
        completed_bytes = 0

        def report_transfer(index: int, name: str, transfer: dict[str, object]) -> None:
            size = file_sizes[index - 1] if len(file_sizes) == len(files) else None
            try:
                current = max(0, int(transfer.get("bytes_current") or 0))
            except (TypeError, ValueError):
                current = 0
            try:
                percent = float(transfer["percent"]) if transfer.get("percent") is not None else None
            except (TypeError, ValueError):
                percent = None
            batch_bytes = completed_bytes + current
            reporter.report(
                phase="uploading",
                message=f"Mengupload {name} ke rclone",
                overall={
                    "current": index - 1,
                    "total": len(files),
                    "percent": (
                        min(100.0, batch_bytes * 100 / total_bytes)
                        if total_bytes
                        else ((index - 1) + (percent or 0) / 100) * 100 / len(files)
                        if files
                        else 100,
                    ),
                    "unit": "files",
                    "files_current": index - 1,
                    "files_total": len(files),
                    "bytes_current": batch_bytes,
                    "bytes_total": total_bytes,
                },
                item={"name": name, "index": index, "total": len(files), "percent": percent, "size_bytes": size},
                transfer=reporter.transfer_metrics(
                    speed_bps=transfer.get("speed_bps"),
                    current_bytes=current,
                    total_bytes=size,
                    eta_seconds=transfer.get("eta_seconds"),
                    percent=percent,
                ),
                counters={"succeeded": index - 1, "failed": 0},
            )

        def progress(index: int, total: int, name: str) -> None:
            nonlocal completed_bytes
            if len(file_sizes) == len(files):
                completed_bytes += file_sizes[index - 1]
            size = file_sizes[index - 1] if len(file_sizes) == len(files) else None
            # A telemetry outage must not turn an already completed remote
            # copy into a false physical upload failure.
            try:
                reporter.report(
                    phase="uploading",
                    message=f"Mengupload {name} ke rclone",
                    overall={
                        "current": index,
                        "total": total,
                        "percent": (
                            completed_bytes * 100 / total_bytes
                            if total_bytes
                            else index * 100 / total if total else 100
                        ),
                        "unit": "files",
                        "files_current": index,
                        "files_total": total,
                        "bytes_current": completed_bytes,
                        "bytes_total": total_bytes,
                    },
                    item={
                        "name": name,
                        "index": index,
                        "total": total,
                        "percent": 100,
                        "size_bytes": size,
                    },
                    transfer=reporter.transfer_metrics(
                        current_bytes=size,
                        total_bytes=size,
                        percent=100,
                    ),
                    counters={"succeeded": index, "failed": 0},
                    force=True,
                )
                reporter.reset_transfer()
            except Exception:
                LOGGER.warning(
                    "Could not publish rclone progress for %s", job_id, exc_info=True
                )

        def cancelled() -> bool:
            return self._job_cancelled(job_id)

        runner = RcloneRunner(
            log_callback=self._append_job_log,
            command_callback=self._command_callback(runtime="rclone_storage"),
            progress_callback=progress,
            cancel_check=cancelled,
            stall_timeout_seconds=getattr(
                self.config, "job_stall_timeout_seconds", 600
            ),
        )
        with self._lock:
            self._rclone_runners[job_id] = runner
        try:
            kwargs = {"remote_names": remote_names} if remote_names is not None else {}
            runner.transfer_callback = lambda value: report_transfer(
                max(1, int(value.get("index") or 1)),
                str(value.get("name") or "File"), value,
            )
            try:
                return runner.copy_files(
                    files,
                    destination,
                    config_path,
                    workspace_root=workspace,
                    config_root=config_root,
                    **kwargs,
                )
            except RcloneError as exc:
                raise QuickModeError(str(exc), code=exc.code) from exc
        finally:
            with self._lock:
                self._rclone_runners.pop(job_id, None)

    def rclone_storage_runtime_readiness(
        self, destination: str
    ) -> dict[str, object]:
        """Probe the selected rclone root using a read-only worker command."""
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        runner = RcloneRunner(stall_timeout_seconds=30)
        return runner.probe_access(
            str(destination or ""), config_path, config_root=config_root
        )

    def rclone_storage_remotes(self) -> dict[str, object]:
        """Return configured rclone remote names and types without secrets."""
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        return {
            "items": list_rclone_remotes(config_path, config_root=config_root),
        }

    def rclone_storage_browse(
        self, destination: str, relative_path: str = "", *, query: str = "",
        sort: str = "name", order: str = "asc", limit: int = 100, offset: int = 0,
    ) -> dict[str, object]:
        """Read one directory below the configured rclone root."""
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        runner = RcloneRunner(stall_timeout_seconds=30)
        return runner.list_directory(
            destination, relative_path, config_path, config_root=config_root,
            query=query, sort=sort, order=order, limit=limit, offset=offset,
        )

    def rclone_storage_folder_summaries(
        self, destination: str, relative_path: str = ""
    ) -> dict[str, object]:
        """Summarize current folder children from one metadata-only inventory."""
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        runner = RcloneRunner(stall_timeout_seconds=120)
        return runner.list_directory_summaries(
            destination, relative_path, config_path, config_root=config_root,
        )

    def rclone_storage_mutate(
        self, destination: str, action: str, path: str, name: str
    ) -> dict[str, object]:
        """Create one remote folder or rename one remote entry."""
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        runner = RcloneRunner(
            stall_timeout_seconds=30,
            command_callback=self._command_callback(runtime="rclone_storage"),
        )
        with self._rclone_storage_lock:
            if action == "create_folder":
                return runner.create_directory(
                    destination, path, name, config_path, config_root=config_root
                )
            if action == "rename":
                return runner.rename_path(
                    destination, path, name, config_path, config_root=config_root
                )
            raise RcloneError(
                "Operasi Storage rclone tidak didukung.",
                code="RCLONE_ACTION_INVALID",
            )

    def rclone_storage_trash(
        self, destination: str, *, limit: int = 100, offset: int = 0
    ) -> dict[str, object]:
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        runner = RcloneRunner(stall_timeout_seconds=120)
        return runner.list_trash(
            destination, config_path, config_root=config_root,
            limit=limit, offset=offset,
        )

    def _storage_rclone_manage_preflight(
        self,
        *,
        job_id: str,
        destination: str,
        action: str,
        sources: list[dict[str, Any]],
        destination_path: str,
        config_path: Path,
        config_root: Path,
        runner: Any,
        reporter: ProgressReporter,
    ) -> dict[str, Any]:
        clean_dst = normalize_relative_path(destination_path)
        items: list[dict[str, Any]] = []
        skipped_items: list[dict[str, Any]] = []
        succeeded = failed = skipped = 0

        expanded_items: list[InventoryItem] = []
        source_complete = True
        stat_fn = getattr(runner, "stat_remote_file", None)
        delete_fn = getattr(runner, "delete_remote_file", None)

        for source in sources:
            src_path = normalize_relative_path(str(source["path"]))
            is_dir = source.get("is_dir") is True
            src_name = posixpath.basename(src_path)
            target_rel_root = f"{clean_dst}/{src_name}" if clean_dst else src_name
            if target_rel_root == src_path or (is_dir and target_rel_root.startswith(src_path + "/")):
                failed += 1
                items.append({
                    "path": src_path,
                    "is_dir": is_dir,
                    "status": "failed",
                    "error_code": "RCLONE_TARGET_INVALID",
                    "error": (
                        "Item tidak dapat dipindahkan ke lokasi asalnya sendiri."
                        if action == "move"
                        else "Item tidak dapat disalin ke lokasi asalnya sendiri."
                    ),
                })
                continue

            if is_dir:
                expanded_items.append(
                    InventoryItem(
                        rel_path=src_name,
                        name=src_name,
                        kind="dir",
                        metadata={"src_path": src_path},
                    )
                )
                src_inv = runner.list_remote_inventory(
                    destination,
                    src_path,
                    config_path,
                    config_root=config_root,
                    recursive=True,
                )
                if not getattr(src_inv, "complete", True):
                    source_complete = False
                    failed += 1
                    items.append({
                        "path": src_path,
                        "is_dir": True,
                        "status": "failed",
                        "cleanup_status": "retained_ambiguous" if action == "move" else "not_requested",
                        "error_code": "RCLONE_LIST_FAILED",
                        "error": getattr(src_inv, "error", None) or "Listing direktori sumber rclone tidak lengkap.",
                    })
                    continue
                for entry in getattr(src_inv, "items", []):
                    child_rel = f"{src_name}/{entry.rel_path}" if entry.rel_path else src_name
                    expanded_items.append(
                        InventoryItem(
                            rel_path=child_rel,
                            name=entry.name,
                            kind=entry.kind,
                            size=entry.size,
                            metadata={"src_path": f"{src_path}/{entry.rel_path}"},
                        )
                    )
            else:
                src_size: int | None = None
                if callable(stat_fn):
                    try:
                        stat_item = stat_fn(destination, "", src_path, config_path, config_root=config_root)
                        if stat_item is not None:
                            src_size = stat_item.size
                    except Exception:
                        src_size = None
                expanded_items.append(
                    InventoryItem(
                        rel_path=src_name,
                        name=src_name,
                        kind="file",
                        size=src_size,
                        metadata={"src_path": src_path},
                    )
                )

        target_inv = runner.list_remote_inventory(
            destination,
            clean_dst,
            config_path,
            config_root=config_root,
            recursive=True,
        )
        exact_check = (
            (lambda rel: stat_fn(destination, clean_dst, rel, config_path, config_root=config_root))
            if callable(stat_fn)
            else None
        )
        plan = plan_inventory_preflight(
            expanded_items,
            target_inv,
            mode=action,  # type: ignore[arg-type]
            source_complete=source_complete,
            exact_target_check=exact_check,
        )

        # Emit all proven skips and preflight failures BEFORE executing any write/copy/move command.
        transfer_decisions = []
        for decision in plan.decisions:
            src_path = str(decision.source.metadata.get("src_path") or decision.source.rel_path)
            if decision.action in {"merge", "mkdir"}:
                continue
            if decision.action == "skip":
                skipped += 1
                cleanup_status = "not_requested"
                if action == "move" and decision.size_verified and callable(delete_fn):
                    try:
                        delete_fn(destination, src_path, config_path, config_root=config_root)
                        cleanup_status = "deleted"
                    except Exception:
                        cleanup_status = "retained_ambiguous"
                elif action == "move":
                    cleanup_status = "retained_existing_target"
                skipped_item = {
                    "path": src_path,
                    "name": decision.source.name,
                    "target_path": f"{clean_dst}/{decision.target_rel_path}".strip("/"),
                    "status": "skipped",
                    "cleanup_status": cleanup_status,
                    "reason_code": decision.reason_code or "STORAGE_TARGET_EXISTS",
                    "reason": decision.reason or "File dengan path dan ukuran sama sudah ada di tujuan; dilewati.",
                }
                skipped_items.append(skipped_item)
                items.append(skipped_item)
                try:
                    self.publisher.emit(job_id, "running", "storage.item_skipped", result={"item": skipped_item})
                except Exception:
                    pass
            elif decision.action == "preflight_failed":
                failed += 1
                items.append({
                    "path": src_path,
                    "name": decision.source.name,
                    "status": "failed",
                    "cleanup_status": "retained_ambiguous" if action == "move" else "not_requested",
                    "error_code": decision.reason_code or "PREFLIGHT_TARGET_UNVERIFIED",
                    "error": decision.reason or "Target rclone tidak dapat diperiksa saat preflight.",
                })
            else:
                transfer_decisions.append(decision)

        total_transfers = len(transfer_decisions)
        for index, decision in enumerate(transfer_decisions, start=1):
            src_path = str(decision.source.metadata.get("src_path") or decision.source.rel_path)
            dst_rel = f"{clean_dst}/{decision.target_rel_path}".strip("/")
            if self._storage_download_cancelled(job_id):
                items.append({"path": src_path, "status": "cancelled", "error_code": "JOB_TERMINATED"})
                skipped += 1
                continue
            try:
                runner.copy_remote_file(
                    destination,
                    src_path,
                    dst_rel,
                    config_path,
                    config_root=config_root,
                )
                cleanup_status = "not_requested"
                if action == "move":
                    verified = False
                    if callable(stat_fn):
                        try:
                            stat_item = stat_fn(
                                destination,
                                clean_dst,
                                decision.target_rel_path,
                                config_path,
                                config_root=config_root,
                            )
                            verified = stat_item is not None and (
                                decision.source.size is None or stat_item.size == decision.source.size
                            )
                        except Exception:
                            verified = False
                    if verified and callable(delete_fn):
                        try:
                            delete_fn(destination, src_path, config_path, config_root=config_root)
                            cleanup_status = "deleted"
                        except Exception:
                            cleanup_status = "retained_ambiguous"
                    else:
                        cleanup_status = "retained_ambiguous"
                succeeded += 1
                items.append({
                    "path": src_path,
                    "name": decision.source.name,
                    "target_path": dst_rel,
                    "status": "succeeded",
                    "cleanup_status": cleanup_status,
                })
            except RcloneError as exc:
                failed += 1
                items.append({
                    "path": src_path,
                    "name": decision.source.name,
                    "status": "failed",
                    "cleanup_status": "retained_ambiguous" if action == "move" else "not_requested",
                    "error_code": exc.code or "RCLONE_OPERATION_FAILED",
                    "error": str(exc),
                })
            except Exception as exc:
                failed += 1
                items.append({
                    "path": src_path,
                    "name": decision.source.name,
                    "status": "failed",
                    "cleanup_status": "retained_ambiguous" if action == "move" else "not_requested",
                    "error_code": "RCLONE_OPERATION_FAILED",
                    "error": str(exc),
                })
            reporter.report(
                phase=action,
                message=f"{action.capitalize()} {decision.source.name} selesai",
                overall={"current": index, "total": max(1, total_transfers), "unit": "items"},
                counters={"succeeded": succeeded, "failed": failed, "skipped": skipped},
                force=True,
            )

        outcome = "succeeded" if failed == 0 else "partial_failure" if (succeeded or skipped) else "failed"
        reporter.report(
            phase=outcome,
            message=f"{action.capitalize()} rclone selesai ({succeeded} berhasil, {skipped} dilewati, {failed} gagal)",
            overall={"current": len(items), "total": max(1, len(items)), "unit": "items"},
            counters={"succeeded": succeeded, "failed": failed, "skipped": skipped},
            force=True,
        )
        return {
            "outcome": outcome,
            "action": action,
            "total": len(items),
            "succeeded": succeeded,
            "skipped": skipped,
            "skipped_items": skipped_items,
            "failed": failed,
            "items": items,
        }

    def _storage_rclone_manage(self, command: dict[str, Any]) -> dict[str, Any]:
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        job_id = str(command.get("job_id") or "")
        destination = str(payload.get("rclone_destination") or "").strip()
        action = str(payload.get("action") or "").strip().lower()
        raw_sources = payload.get("sources")
        sources = [item for item in raw_sources if isinstance(item, dict)] if isinstance(raw_sources, list) else []
        destination_path = str(payload.get("destination_path") or "")
        trashed = payload.get("trashed") is True
        if action not in {"copy", "move", "trash", "restore", "purge"}:
            raise RcloneError("Operasi Storage rclone tidak didukung.", code="RCLONE_ACTION_INVALID")
        if not destination or not sources or len(sources) > 200:
            raise RcloneError("Pilihan Storage rclone tidak valid.", code="RCLONE_ACTION_REQUEST_INVALID")

        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        reporter = ProgressReporter(self.publisher, job_id)
        runner = RcloneRunner(
            log_callback=self._append_job_log,
            command_callback=self._command_callback(runtime="rclone_storage"),
            stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
            cancel_check=lambda: self._storage_download_cancelled(job_id),
        )
        with self._lock:
            self._rclone_runners[job_id] = runner

        deduplicated: list[dict[str, Any]] = []
        seen: set[str] = set()
        for source in sources:
            path = str(source.get("path") or "").strip("/")
            item_id = str(source.get("id") or "").strip()[:256]
            parts = path.split("/") if path else []
            if (
                not path or len(path) > 2048
                or "\0" in path
                or any(not part or part in {".", ".."} for part in parts)
            ):
                raise RcloneError("Path sumber rclone tidak valid.", code="RCLONE_BROWSER_PATH_INVALID")
            if path in seen:
                continue
            seen.add(path)
            deduplicated.append({
                "path": path,
                "is_dir": source.get("is_dir") is True,
                "id": item_id,
            })
        # Parent selections subsume their children, avoiding duplicate writes.
        ordered = sorted(deduplicated, key=lambda item: (str(item["path"]).count("/"), str(item["path"])))
        sources = []
        selected_roots: list[str] = []
        for item in ordered:
            path = str(item["path"])
            if any(path.startswith(parent + "/") for parent in selected_roots):
                continue
            selected_roots.append(path)
            sources.append(item)

        if (
            action in {"copy", "move"}
            and callable(getattr(runner, "list_remote_inventory", None))
            and callable(getattr(runner, "copy_remote_file", None))
        ):
            try:
                return self._storage_rclone_manage_preflight(
                    job_id=job_id,
                    destination=destination,
                    action=action,
                    sources=sources,
                    destination_path=destination_path,
                    config_path=config_path,
                    config_root=config_root,
                    runner=runner,
                    reporter=reporter,
                )
            finally:
                with self._lock:
                    if self._rclone_runners.get(job_id) is runner:
                        self._rclone_runners.pop(job_id, None)

        items: list[dict[str, Any]] = []
        succeeded = failed = skipped = 0
        total = len(sources)
        reporter.report(
            phase="queued",
            message=f"Menyiapkan {total} operasi rclone",
            overall={"current": 0, "total": total, "unit": "items"},
            counters={"succeeded": 0, "failed": 0, "skipped": 0},
            force=True,
        )
        for index, source in enumerate(sources, start=1):
            path = str(source["path"])
            is_dir = source["is_dir"] is True
            if self._storage_download_cancelled(job_id):
                items.append({"path": path, "status": "cancelled", "error_code": "JOB_TERMINATED"})
                skipped += 1
                continue
            source_name = path.rsplit("/", 1)[-1]
            transfer_latest: dict[str, Any] = {}

            def report_transfer(transfer: dict[str, object]) -> None:
                transfer_latest.update(transfer)
                reporter.report(
                    phase=action,
                    message=f"{action.capitalize()} {source_name}",
                    overall={"current": index - 1, "total": total, "unit": "items"},
                    item={"name": source_name, "path": path, "index": index, "total": total,
                          "percent": transfer.get("percent"), "size_bytes": transfer.get("bytes_total")},
                    transfer=reporter.transfer_metrics(
                        speed_bps=transfer.get("speed_bps"),
                        current_bytes=transfer.get("bytes_current"),
                        total_bytes=transfer.get("bytes_total"),
                        eta_seconds=transfer.get("eta_seconds"),
                        percent=transfer.get("percent"),
                    ),
                    counters={"succeeded": succeeded, "failed": failed, "skipped": skipped},
                )

            try:
                result = runner.manage_storage_item(
                    destination,
                    action=action,
                    path=path,
                    is_dir=is_dir,
                    config_path=config_path,
                    config_root=config_root,
                    destination_path=destination_path,
                    trashed=trashed,
                    item_id=str(source.get("id") or ""),
                    selected_restore_sources=sources if action == "restore" else None,
                    progress_callback=report_transfer,
                )
                item = {"path": path, "is_dir": is_dir, **result}
                status = str(item.get("status") or "succeeded")
                if status == "succeeded":
                    succeeded += 1
                elif status == "partial":
                    failed += 1
                items.append(item)
            except RcloneError as exc:
                failed += 1
                items.append({
                    "path": path,
                    "is_dir": is_dir,
                    "status": "failed",
                    "error_code": exc.code or "RCLONE_OPERATION_FAILED",
                    "error": str(exc),
                    "transfer": transfer_latest or None,
                })
            except Exception as exc:
                failed += 1
                items.append({
                    "path": path,
                    "is_dir": is_dir,
                    "status": "failed",
                    "error_code": "RCLONE_OPERATION_FAILED",
                    "error": "rclone gagal menjalankan operasi ini.",
                    "failure_type": type(exc).__name__,
                    "transfer": transfer_latest or None,
                })
            reporter.report(
                phase=action,
                message=f"{action.capitalize()} {source_name} selesai",
                overall={"current": index, "total": total, "unit": "items"},
                item={"name": source_name, "path": path, "index": index, "total": total, "status": items[-1]["status"]},
                counters={"succeeded": succeeded, "failed": failed, "skipped": skipped},
                force=True,
            )
        outcome = "succeeded" if failed == 0 and skipped == 0 else "partial_failure" if succeeded else "failed"
        reporter.report(
            phase=outcome,
            message=f"Operasi rclone selesai: {succeeded} berhasil, {failed} gagal, {skipped} dibatalkan",
            overall={"current": succeeded + failed + skipped, "total": total, "unit": "items"},
            counters={"succeeded": succeeded, "failed": failed, "skipped": skipped},
            force=True,
        )
        return {"outcome": outcome, "action": action, "total": total,
                "succeeded": succeeded, "failed": failed, "skipped": skipped, "items": items}

    @staticmethod
    def _storage_source_identity(path: Path) -> dict[str, int]:
        info = path.stat(follow_symlinks=False)
        return {
            "device": int(info.st_dev), "inode": int(info.st_ino),
            "size": int(info.st_size), "mtime_ns": int(info.st_mtime_ns),
        }

    @staticmethod
    def _same_storage_source(path: Path, expected: dict[str, Any]) -> bool:
        try:
            current = StorageExecutorMixin._storage_source_identity(path)
        except OSError:
            return False
        return all(current.get(key) == expected.get(key) for key in ("device", "inode", "size", "mtime_ns"))

    def _storage_move_cleanup(
        self, path: Path, root: Path, expected: dict[str, Any]
    ) -> str:
        """Delete one unchanged source after a confirmed remote upload."""
        try:
            path.resolve(strict=False).relative_to(root.resolve())
        except ValueError:
            return "retained_unsafe_path"
        if not path.exists():
            return "deleted"
        if not self._same_storage_source(path, expected):
            return "skipped_source_changed"
        try:
            path.unlink()
        except OSError:
            return "cleanup_failed"
        parent = path.parent
        root = root.resolve()
        while parent != root:
            try:
                parent.resolve().relative_to(root)
                parent.rmdir()
            except (OSError, ValueError):
                break
            parent = parent.parent
        return "deleted"

    def reconcile_rclone_storage_recovery(
        self,
        command_id: str,
        folder_path: str,
        destination: str,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Verify interrupted rclone sends without resending them."""
        store = getattr(self, "command_store", None)
        persist = getattr(store, "record_storage_upload_item", None)
        read_items = getattr(store, "storage_upload_items", None)
        if not callable(persist) or not callable(read_items):
            return items
        try:
            root = self._workspace_path(str(folder_path or ""))
            workspace = self._quick_workspace(self.config)
            config_path = Path(
                getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
            ).resolve()
            config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        except Exception:
            LOGGER.warning("Could not prepare rclone Storage recovery for %s", command_id)
            return items
        runner = RcloneRunner(
            log_callback=self._append_job_log,
            command_callback=self._command_callback(runtime="rclone_storage"),
            stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
        )
        batch_candidates: list[tuple[dict[str, Any], dict[str, Any], str, Path]] = []
        legacy_candidates: list[dict[str, Any]] = []
        pending_cleanup_candidates: list[tuple[dict[str, Any], dict[str, Any], str, Path]] = []
        for checkpoint in items:
            if not isinstance(checkpoint, dict):
                continue
            uploaded = checkpoint.get("uploaded_item")
            if not isinstance(uploaded, dict) or uploaded.get("provider") != "rclone":
                continue
            cleanup_pending = (
                checkpoint.get("status") == "succeeded"
                and uploaded.get("transfer_mode") == "move"
                and uploaded.get("cleanup_status") == "pending"
            )
            if checkpoint.get("status") != "needs_reconciliation" and not cleanup_pending:
                continue
            relative = str(checkpoint.get("path") or "")
            parts = relative.split("/")
            if not relative or relative.startswith("/") or any(part in {"", ".", ".."} for part in parts):
                continue
            source = root.joinpath(*parts)
            target_path = str(uploaded.get("target_path") or "")
            identity = uploaded.get("source_identity")
            if (
                not target_path
                or not isinstance(identity, dict)
            ):
                continue
            if cleanup_pending:
                pending_cleanup_candidates.append((checkpoint, uploaded, relative, source))
                continue
            if isinstance(uploaded.get("rclone_path"), str):
                batch_candidates.append((checkpoint, uploaded, relative, source))
            else:
                legacy_candidates.append(checkpoint)

        # A durable succeeded+pending checkpoint proves remote verification ran
        # before the crash. Resolve its cleanup locally; never require the source
        # to still exist before recording that an earlier unlink completed.
        for checkpoint, uploaded, relative, source in pending_cleanup_candidates:
            if uploaded.get("verified_name_size") is not True:
                cleanup_status = "retained_unverified"
            elif source.is_symlink():
                cleanup_status = "skipped_source_changed"
            elif not source.exists():
                cleanup_status = "deleted"
            else:
                cleanup_status = self._storage_move_cleanup(
                    source, root, uploaded.get("source_identity") or {}
                )
            updated = {**uploaded, "cleanup_status": cleanup_status}
            persist(
                command_id,
                relative,
                file_name=str(checkpoint.get("name") or source.name),
                status="succeeded",
                attempt=int(checkpoint.get("attempt") or 0),
                retryable=False,
                result_item=updated,
            )

        if batch_candidates:
            valid_candidates: list[tuple[dict[str, Any], dict[str, Any], str, Path]] = []
            for checkpoint, uploaded, relative, source in batch_candidates:
                identity = uploaded.get("source_identity")
                try:
                    source.resolve(strict=True).relative_to(root.resolve())
                except (OSError, ValueError):
                    continue
                if not isinstance(identity, dict) or not self._same_storage_source(source, identity):
                    continue
                valid_candidates.append((checkpoint, uploaded, relative, source))
            if valid_candidates:
                try:
                    rclone_path = str(valid_candidates[0][1].get("rclone_path") or "")
                    preserve_structure = valid_candidates[0][1].get("preserve_structure") is True
                    if any(
                        str(uploaded.get("rclone_path") or "") != rclone_path
                        or (uploaded.get("preserve_structure") is True) != preserve_structure
                        for _, uploaded, _, _ in valid_candidates
                    ):
                        raise RcloneError("Path batch rclone tidak konsisten.", code="RCLONE_VERIFY_UNAVAILABLE")
                    with tempfile.TemporaryDirectory(
                        prefix="storage-rclone-recovery-", dir=workspace
                    ) as temp_dir:
                        file_list = Path(temp_dir) / "verify-files-from0.bin"
                        verification_source = root
                        relative_paths = [
                            relative if preserve_structure else str(
                                uploaded.get("target_relative") or PurePosixPath(relative).name
                            )
                            for _, uploaded, relative, _ in valid_candidates
                        ]
                        if not preserve_structure and any(
                            relative != target_relative
                            for (_, _, relative, _), target_relative in zip(valid_candidates, relative_paths)
                        ):
                            verification_source = Path(temp_dir) / "flat-source"
                            verification_source.mkdir()
                            for (_, _, _, source), target_relative in zip(valid_candidates, relative_paths):
                                os.link(source, verification_source / target_relative, follow_symlinks=False)
                        file_list.write_bytes(
                            b"\0".join(os.fsencode(path) for path in relative_paths) + b"\0"
                        )
                        remote_target, _ = runner._remote_path(destination, rclone_path)
                        evidence = runner.verify_folder_files(
                            verification_source,
                            remote_target,
                            config_path,
                            workspace_root=workspace,
                            config_root=config_root,
                            files_from0=file_list,
                            expected_paths=relative_paths,
                        )
                except Exception as exc:
                    LOGGER.warning("Could not batch-verify interrupted rclone Storage job %s", command_id)
                    evidence = {
                        "complete": False, "verified": [], "missing": [],
                        "different": [], "errors": [],
                        "reason_code": str(getattr(exc, "code", "") or "RCLONE_VERIFY_UNAVAILABLE"),
                    }
                verified_paths = set(evidence.get("verified") or [])
                missing_paths = set(evidence.get("missing") or [])
                reason = str(evidence.get("reason_code") or "RCLONE_UPLOAD_AMBIGUOUS")
                for checkpoint, uploaded, relative, source in valid_candidates:
                    target_relative = (
                        relative
                        if uploaded.get("preserve_structure") is True
                        else str(uploaded.get("target_relative") or PurePosixPath(relative).name)
                    )
                    if target_relative in verified_paths:
                        previously_confirmed_move = (
                            checkpoint.get("status") == "succeeded"
                            and uploaded.get("transfer_mode") == "move"
                            and uploaded.get("verified_name_size") is True
                        )
                        updated = {
                            **uploaded,
                            "status": "succeeded",
                            "upload_status": "succeeded",
                            "verified_name_size": True,
                            "verification_method": "name_size",
                            "error_code": "",
                            "error": "",
                            "cleanup_status": (
                                "pending"
                                if uploaded.get("transfer_mode") == "move" and previously_confirmed_move
                                else "retained_unconfirmed"
                                if uploaded.get("transfer_mode") == "move"
                                else "not_requested"
                            ),
                        }
                        updated.pop("verified_full_content", None)
                        persist(
                            command_id,
                            relative,
                            file_name=str(checkpoint.get("name") or source.name),
                            status="succeeded",
                            attempt=int(checkpoint.get("attempt") or 0),
                            retryable=False,
                            result_item=updated,
                        )
                    elif target_relative in missing_paths:
                        updated = {
                            **uploaded,
                            "status": "failed",
                            "upload_status": "failed",
                            "cleanup_status": (
                                "retained_upload_failed"
                                if uploaded.get("transfer_mode") == "move"
                                else "not_requested"
                            ),
                            "error_code": "RCLONE_UPLOAD_NOT_PRESENT",
                            "error": "Pemeriksaan lengkap tidak menemukan file di tujuan; aman untuk Retry.",
                            "retryable": True,
                        }
                        updated.pop("verified_full_content", None)
                        persist(
                            command_id,
                            relative,
                            file_name=str(checkpoint.get("name") or source.name),
                            status="failed",
                            attempt=int(checkpoint.get("attempt") or 0),
                            retryable=True,
                            error_code=updated["error_code"],
                            error_message=updated["error"],
                            result_item=updated,
                        )
                    else:
                        updated = {
                            **uploaded,
                            "status": "needs_reconciliation",
                            "upload_status": "needs_reconciliation",
                            "cleanup_status": (
                                "retained_ambiguous"
                                if uploaded.get("transfer_mode") == "move"
                                else "not_requested"
                            ),
                            "error_code": reason,
                            "error": "Upload rclone belum terkonfirmasi oleh pemeriksaan nama dan ukuran.",
                        }
                        updated.pop("verified_full_content", None)
                        persist(
                            command_id,
                            relative,
                            file_name=str(checkpoint.get("name") or source.name),
                            status="needs_reconciliation",
                            attempt=int(checkpoint.get("attempt") or 0),
                            retryable=False,
                            error_code=updated["error_code"],
                            error_message=updated["error"],
                            result_item=updated,
                        )

        for checkpoint in legacy_candidates:
            uploaded = checkpoint.get("uploaded_item")
            if not isinstance(uploaded, dict):
                continue
            relative = str(checkpoint.get("path") or "")
            parts = relative.split("/")
            if not relative or relative.startswith("/") or any(part in {"", ".", ".."} for part in parts):
                continue
            source = root.joinpath(*parts)
            target_path = str(uploaded.get("target_path") or "")
            identity = uploaded.get("source_identity")
            if not target_path or not isinstance(identity, dict) or not self._same_storage_source(source, identity):
                continue
            try:
                source.resolve(strict=True).relative_to(root.resolve())
                evidence = runner.verify_files(
                    [source],
                    str(destination or ""),
                    config_path,
                    workspace_root=workspace,
                    config_root=config_root,
                    remote_names=[target_path],
                )
            except Exception:
                LOGGER.warning("Could not verify legacy rclone Storage item for %s", command_id)
                evidence = {"complete": False, "reason_code": "RCLONE_VERIFY_UNAVAILABLE"}
            if evidence.get("complete") is True:
                updated = {
                    **uploaded,
                    "status": "succeeded",
                    "upload_status": "succeeded",
                    "verified_name_size": True,
                    "verification_method": "name_size",
                    "error_code": "",
                    "error": "",
                    "cleanup_status": "pending" if uploaded.get("transfer_mode") == "move" else "not_requested",
                }
                updated.pop("verified_full_content", None)
                if updated.get("transfer_mode") == "move":
                    updated["cleanup_status"] = self._storage_move_cleanup(source, root, identity)
                persist(
                    command_id,
                    relative,
                    file_name=str(checkpoint.get("name") or source.name),
                    status="succeeded",
                    attempt=int(checkpoint.get("attempt") or 0),
                    retryable=False,
                    result_item=updated,
                )
            else:
                updated = {
                    **uploaded,
                    "status": "needs_reconciliation",
                    "upload_status": "needs_reconciliation",
                    "cleanup_status": "retained_ambiguous" if uploaded.get("transfer_mode") == "move" else "not_requested",
                    "error_code": str(evidence.get("reason_code") or "RCLONE_UPLOAD_AMBIGUOUS"),
                    "error": "Upload rclone belum dapat dibuktikan lengkap; file sumber dipertahankan.",
                }
                updated.pop("verified_full_content", None)
                persist(
                    command_id,
                    relative,
                    file_name=str(checkpoint.get("name") or source.name),
                    status="needs_reconciliation",
                    attempt=int(checkpoint.get("attempt") or 0),
                    retryable=False,
                    error_code=updated["error_code"],
                    error_message=updated["error"],
                    result_item=updated,
                )
        return read_items(command_id)

    def storage_move_cleanup_reconciled(
        self, source_job_id: str, folder_path: str, relative_path: str
    ) -> dict[str, str]:
        """Cleanup using worker-private metadata after gateway reconciliation confirms delivery."""
        raw = str(relative_path or "")
        parts = raw.split("/")
        if not raw or raw.startswith("/") or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("STORAGE_MOVE_PATH_INVALID")
        store = getattr(self, "command_store", None)
        load_source = getattr(store, "storage_upload_items_for_job", None)
        source = load_source(source_job_id) if callable(load_source) else None
        matches = [
            item for item in source.get("items", [])
            if isinstance(item, dict) and str(item.get("path") or "") == raw
        ] if isinstance(source, dict) else []
        if not matches:
            return {"cleanup_status": "retained_unverified"}
        checkpoint = matches[0]
        saved = checkpoint.get("uploaded_item")
        identity = saved.get("source_identity") if isinstance(saved, dict) else None
        if not isinstance(identity, dict) or set(identity) != {"device", "inode", "size", "mtime_ns"}:
            return {"cleanup_status": "retained_unverified"}
        try:
            expected = {key: int(identity[key]) for key in ("device", "inode", "size", "mtime_ns")}
            root = self._workspace_path(str(folder_path or ""))
        except (TypeError, ValueError, OSError):
            return {"cleanup_status": "retained_unverified"}
        candidate = root.joinpath(*parts)
        cleanup_status = str(saved.get("cleanup_status") or "") if isinstance(saved, dict) else ""
        if cleanup_status not in {"", "pending", "retained_ambiguous"}:
            return {"cleanup_status": cleanup_status}
        cleanup_status = self._storage_move_cleanup(candidate, root, expected)
        updated = {**saved, "upload_status": "succeeded", "cleanup_status": cleanup_status}
        persist = getattr(store, "record_storage_upload_item", None)
        if callable(persist):
            persist(
                str(source.get("command_id") or ""), raw,
                file_name=str(checkpoint.get("name") or Path(raw).name),
                status="succeeded", attempt=int(checkpoint.get("attempt") or 0),
                retryable=False, result_item=updated,
            )
        return {"cleanup_status": cleanup_status}

    def _storage_upload_rclone(
        self, command: dict[str, Any], payload: dict[str, Any], *, upload_item_callback=None
    ) -> dict[str, Any]:
        return self._storage_upload_rclone_folder(
            command, payload, upload_item_callback=upload_item_callback
        )

    def _storage_upload_rclone_folder(
        self, command: dict[str, Any], payload: dict[str, Any], *, upload_item_callback=None
    ) -> dict[str, Any]:
        """Upload one Storage folder with one copy and one final size check."""
        del upload_item_callback
        command_id = str(command.get("command_id") or "").strip()
        job_id = str(command.get("job_id") or "").strip()
        if not command_id or not job_id:
            raise RuntimeError("STORAGE_CHECKPOINT_UNAVAILABLE: rclone upload requires a durable command.")
        store = getattr(self, "command_store", None)
        persist = getattr(store, "record_storage_upload_item", None)
        read_items = getattr(store, "storage_upload_items", None)
        if not callable(persist) or not callable(read_items):
            raise RuntimeError("STORAGE_CHECKPOINT_UNAVAILABLE: worker tidak dapat menyimpan hasil per file.")

        root = self._workspace_path(str(payload.get("folder_path") or ""))
        if not root.is_dir():
            raise ValueError("STORAGE_SOURCE_INVALID: folder Workspace tidak ditemukan.")
        workspace = self._quick_workspace(self.config).resolve()
        try:
            root.resolve().relative_to(workspace)
        except ValueError as exc:
            raise ValueError("STORAGE_SOURCE_INVALID: folder harus berada di dalam Workspace.") from exc

        preserve_structure = payload.get("preserve_structure", True) is True
        root_files_only = payload.get("root_files_only") is True
        transfer_mode = "move" if payload.get("transfer_mode") == "move" else "copy"
        destination = str(payload.get("rclone_destination") or "").strip()
        rclone_path = str(payload.get("rclone_path") or "").strip("/")
        parts = rclone_path.split("/") if rclone_path else []
        if (
            len(rclone_path) > 2048
            or "\0" in rclone_path
            or any(not part or part in {".", ".."} for part in parts)
        ):
            raise ValueError("RCLONE_BROWSER_PATH_INVALID: tujuan harus berada di bawah root rclone.")

        source_paths = root.iterdir() if root_files_only else root.rglob("*")
        files = sorted(
            path for path in source_paths
            if path.is_file() and not path.is_symlink()
        )
        allowed = {str(item) for item in (payload.get("allowed_names") or []) if str(item)}
        if allowed:
            files = [path for path in files if path.name in allowed]
        retry_paths = payload.get("_storage_retry_paths")
        if isinstance(retry_paths, list):
            selected = {str(item).strip() for item in retry_paths}
            files = [path for path in files if path.relative_to(root).as_posix() in selected]

        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()
        config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
        previous = {
            str(item.get("path") or ""): item
            for item in read_items(command_id)
            if isinstance(item, dict)
        }

        def remote_name(relative: str) -> str:
            target_relative = relative if preserve_structure else PurePosixPath(relative).name
            return "/".join(part for part in (rclone_path, target_relative) if part)

        for path in files:
            relative = path.relative_to(root).as_posix()
            if relative in previous:
                continue
            try:
                identity = self._storage_source_identity(path)
            except OSError:
                identity = {}
            item = {
                "path": relative,
                "name": path.name,
                "provider": "rclone",
                "target_path": remote_name(relative),
                "rclone_path": rclone_path,
                "target_relative": relative if preserve_structure else PurePosixPath(relative).name,
                "preserve_structure": preserve_structure,
                "status": "pending",
                "upload_status": "pending",
                "cleanup_status": "pending" if transfer_mode == "move" else "not_requested",
                "source_identity": identity,
                "transfer_mode": transfer_mode,
                "verification_method": "name_size",
            }
            persist(
                command_id, relative, file_name=path.name, status="pending", attempt=0,
                retryable=False, result_item=item,
            )
        previous = {
            str(item.get("path") or ""): item
            for item in read_items(command_id)
            if isinstance(item, dict)
        }
        attempts_raw = payload.get("_storage_file_attempts")
        attempt_baseline = attempts_raw if isinstance(attempts_raw, dict) else {}

        records: list[dict[str, Any]] = []
        seen_target_paths: set[str] = set()
        total_bytes: int | None = 0
        for path in files:
            relative = path.relative_to(root).as_posix()
            target_relative = relative if preserve_structure else PurePosixPath(relative).name
            source_collision = not preserve_structure and target_relative in seen_target_paths
            seen_target_paths.add(target_relative)
            prior = previous.get(relative, {})
            saved = prior.get("uploaded_item")
            saved = saved if isinstance(saved, dict) else {}
            try:
                prior_attempt = max(0, int(prior.get("attempt") or 0))
            except (TypeError, ValueError):
                prior_attempt = 0
            try:
                baseline = max(0, int(attempt_baseline.get(relative) or 0))
            except (TypeError, ValueError):
                baseline = 0
            prior_status = str(prior.get("status") or "pending")
            attempt = (
                max(1, prior_attempt)
                if prior_status in {"sending", "needs_reconciliation"}
                else max(prior_attempt, baseline) + 1
            )
            try:
                identity = self._storage_source_identity(path)
            except OSError:
                identity = {}
            saved_identity = saved.get("source_identity")
            if isinstance(saved_identity, dict):
                identity = saved_identity
            try:
                size = max(0, int(path.stat().st_size))
            except OSError:
                size = None
            if size is None or total_bytes is None:
                total_bytes = None
            else:
                total_bytes += size
            item = {
                "path": relative,
                "name": path.name,
                "provider": "rclone",
                "target_path": remote_name(relative),
                "rclone_path": rclone_path,
                "target_relative": relative if preserve_structure else PurePosixPath(relative).name,
                "preserve_structure": preserve_structure,
                "status": prior_status,
                "upload_status": str(saved.get("upload_status") or prior_status),
                "cleanup_status": str(
                    saved.get("cleanup_status")
                    or ("pending" if transfer_mode == "move" else "not_requested")
                ),
                "source_identity": identity,
                "transfer_mode": transfer_mode,
                "verification_method": "name_size",
            }
            if saved:
                item.update(saved)
            records.append({
                "path": path,
                "relative": relative,
                "target_relative": target_relative,
                "target_path": remote_name(relative),
                "size": size,
                "attempt": attempt,
                "prior_status": prior_status,
                "item": item,
                "source_collision": source_collision,
                "verify_only": prior_status in {"sending", "needs_reconciliation"},
                "verify_pending_move": (
                    prior_status == "succeeded"
                    and transfer_mode == "move"
                    and item.get("cleanup_status") in {"pending", "retained_ambiguous"}
                ),
            })

        reporter = ProgressReporter(self.publisher, job_id)
        if not records:
            reporter.report(
                phase="completed", message="Folder tidak memiliki file untuk diunggah ke rclone",
                overall={"current": 0, "total": 0, "percent": 100, "unit": "files"},
                counters={"succeeded": 0, "failed": 0, "skipped": 0}, force=True,
            )
            return {
                "outcome": "succeeded", "provider": "rclone", "transfer_mode": transfer_mode,
                "target_path": rclone_path, "total": 0, "succeeded": 0, "skipped": 0,
                "skipped_items": [], "failed": [], "items": [], "retryable": False,
                "verification_method": "name_size",
            }

        runner = RcloneRunner(
            log_callback=self._append_job_log,
            command_callback=self._command_callback(runtime="rclone_storage"),
            cancel_check=lambda: self._job_cancelled(job_id),
            stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
        )
        with self._lock:
            self._rclone_runners[job_id] = runner

        completed_count = 0
        successes = 0
        skipped = 0
        failures: list[dict[str, Any]] = []
        skipped_items: list[dict[str, Any]] = []
        output_by_path: dict[str, dict[str, Any]] = {}
        completed_bytes: int | None = 0 if total_bytes is not None else None
        transfer_candidates: list[dict[str, Any]] = []
        verification_candidates: list[dict[str, Any]] = []
        copied_paths: set[str] = set()

        def persist_record(
            record: dict[str, Any],
            status: str,
            *,
            retryable: bool = False,
            error_code: str = "",
            error: str = "",
        ) -> dict[str, Any]:
            item = record["item"]
            item.update(
                status=status,
                upload_status=status,
                error_code=error_code,
                error=error,
                retryable=retryable,
                verification_method="name_size",
            )
            item.pop("verified_full_content", None)
            persist(
                command_id,
                record["relative"],
                file_name=str(item.get("name") or record["path"].name),
                status=status,
                attempt=int(record["attempt"]),
                retryable=retryable,
                error_code=error_code,
                error_message=error,
                result_item=item,
            )
            output_by_path[record["relative"]] = item
            return item

        def mark_skipped(record: dict[str, Any], *, reason: str = "target_exists") -> None:
            nonlocal skipped, completed_count, completed_bytes
            item = record["item"]
            item.update(
                reason_code=(
                    "STORAGE_SOURCE_TARGET_COLLISION"
                    if reason == "source_collision"
                    else "STORAGE_TARGET_EXISTS"
                ),
                reason=(
                    "Nama file yang sama muncul di folder sumber; file ini dilewati."
                    if reason == "source_collision"
                    else "File dengan nama ini sudah ada di tujuan; file dilewati tanpa menimpa."
                ),
                cleanup_status=(
                    "retained_existing_target" if transfer_mode == "move" else "not_requested"
                ),
            )
            persist_record(record, "skipped")
            skipped += 1
            skipped_items.append(item)
            completed_count += 1
            if completed_bytes is not None and record["size"] is not None:
                completed_bytes += int(record["size"])
            else:
                completed_bytes = None

        try:
            # Let one folder-copy command skip existing names atomically. A
            # separate remote inventory would add another listing round trip and
            # still leave a race between listing and transfer.
            for record in records:
                prior_status = record["prior_status"]
                if prior_status == "succeeded":
                    item = record["item"]
                    if record["verify_pending_move"]:
                        verification_candidates.append(record)
                    else:
                        successes += 1
                        completed_count += 1
                        if completed_bytes is not None and record["size"] is not None:
                            completed_bytes += int(record["size"])
                        else:
                            completed_bytes = None
                        output_by_path[record["relative"]] = item
                    continue
                if prior_status == "skipped":
                    mark_skipped(record)
                    continue
                if record["verify_only"]:
                    verification_candidates.append(record)
                    continue
                if record["source_collision"]:
                    mark_skipped(record, reason="source_collision")
                    continue
                transfer_candidates.append(record)
                verification_candidates.append(record)

            renamed_candidates: list[tuple[dict[str, Any], str]] = []
            list_remote_inv = getattr(runner, "list_remote_inventory", None)
            if transfer_candidates and callable(list_remote_inv):
                target_inv = list_remote_inv(
                    destination,
                    rclone_path,
                    config_path,
                    config_root=config_root,
                    recursive=preserve_structure,
                )
                stat_remote = getattr(runner, "stat_remote_file", None)
                exact_remote_check = (
                    (lambda rel: stat_remote(destination, rclone_path, rel, config_path, config_root=config_root))
                    if callable(stat_remote)
                    else None
                )
                src_inv_items = [
                    InventoryItem(
                        rel_path=str(rec["target_relative"]),
                        name=rec["path"].name,
                        kind="file",
                        size=rec["size"],
                        metadata={"relative": rec["relative"]},
                    )
                    for rec in transfer_candidates
                ]
                plan = plan_inventory_preflight(
                    src_inv_items,
                    target_inv,
                    mode="upload",
                    exact_target_check=exact_remote_check,
                )
                rec_by_rel = {rec["relative"]: rec for rec in transfer_candidates}
                kept_transfers: list[dict[str, Any]] = []
                kept_verifications: list[dict[str, Any]] = [
                    rec for rec in verification_candidates if rec not in transfer_candidates
                ]
                for decision in plan.decisions:
                    rec = rec_by_rel.get(str(decision.source.metadata.get("relative") or ""))
                    if rec is None:
                        continue
                    if decision.action == "skip":
                        mark_skipped(rec)
                        if transfer_mode == "move" and decision.size_verified:
                            cleanup = self._storage_move_cleanup(
                                rec["path"], root, rec["item"].get("source_identity", {})
                            )
                            rec["item"]["cleanup_status"] = cleanup
                            persist_record(rec, "skipped")
                        try:
                            self.publisher.emit(
                                job_id,
                                "running",
                                "storage.item_skipped",
                                result={"item": rec["item"]},
                            )
                        except Exception:
                            pass
                    elif decision.action == "preflight_failed":
                        rec["item"]["cleanup_status"] = (
                            "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                        )
                        persist_record(
                            rec,
                            "failed",
                            retryable=True,
                            error_code=decision.reason_code or "PREFLIGHT_TARGET_UNVERIFIED",
                            error=decision.reason or "Target rclone tidak dapat diperiksa.",
                        )
                        failures.append(rec["item"])
                        completed_count += 1
                    elif decision.action == "rename":
                        renamed_candidates.append((rec, decision.target_rel_path))
                    else:
                        kept_transfers.append(rec)
                        kept_verifications.append(rec)
                transfer_candidates = kept_transfers
                verification_candidates = kept_verifications

            stat_remote_fn = getattr(runner, "stat_remote_file", None)
            for rec, renamed_rel in renamed_candidates:
                if self._job_cancelled(job_id):
                    raise QuickModeError("Upload dibatalkan oleh user.")
                remote_target_rel = "/".join(part for part in (rclone_path, renamed_rel) if part)
                copy_file_fn = getattr(runner, "copy_file_to_remote", None)
                if not callable(copy_file_fn):
                    rec["item"]["cleanup_status"] = (
                        "retained_upload_failed" if transfer_mode == "move" else "not_requested"
                    )
                    persist_record(
                        rec,
                        "failed",
                        retryable=True,
                        error_code="RCLONE_RUNTIME_UNAVAILABLE",
                        error="Worker tidak mendukung copy_file_to_remote untuk file bersuffix.",
                    )
                    failures.append(rec["item"])
                    completed_count += 1
                    continue
                rec["item"].update(status="sending", upload_status="sending", target_path=remote_target_rel)
                persist_record(rec, "sending")
                try:
                    copy_file_fn(
                        rec["path"],
                        destination,
                        remote_target_rel,
                        config_path,
                        config_root=config_root,
                    )
                    cleanup = "not_requested"
                    if transfer_mode == "move":
                        verified = False
                        if callable(stat_remote_fn):
                            try:
                                stat_item = stat_remote_fn(
                                    destination,
                                    rclone_path,
                                    renamed_rel,
                                    config_path,
                                    config_root=config_root,
                                )
                                verified = stat_item is not None and (
                                    rec["size"] is None or stat_item.size == rec["size"]
                                )
                            except Exception:
                                verified = False
                        if verified:
                            cleanup = self._storage_move_cleanup(
                                rec["path"], root, rec["item"].get("source_identity", {})
                            )
                        else:
                            cleanup = "retained_ambiguous"
                    rec["item"]["cleanup_status"] = cleanup
                    persist_record(rec, "succeeded")
                    successes += 1
                    completed_count += 1
                    if completed_bytes is not None and rec["size"] is not None:
                        completed_bytes += int(rec["size"])
                except Exception as exc:
                    rec["item"]["cleanup_status"] = (
                        "retained_upload_failed" if transfer_mode == "move" else "not_requested"
                    )
                    persist_record(
                        rec,
                        "failed",
                        retryable=True,
                        error_code=getattr(exc, "code", "") or "RCLONE_UPLOAD_FAILED",
                        error=str(exc),
                    )
                    failures.append(rec["item"])
                    completed_count += 1

            if transfer_candidates or verification_candidates:
                copy_files = [record["target_relative"] for record in transfer_candidates]
                verify_files = [record["target_relative"] for record in verification_candidates]
                copy_error: Exception | None = None

                if transfer_candidates:
                    for record in transfer_candidates:
                        record["item"].update(status="sending", upload_status="sending")
                        persist_record(record, "sending")
                    runner.transfer_callback = None

                def transfer_progress(value: dict[str, object]) -> None:
                    try:
                        active_bytes = max(0, int(value.get("bytes_current") or 0))
                    except (TypeError, ValueError):
                        active_bytes = 0
                    try:
                        batch_bytes = max(
                            0, int(value.get("batch_bytes_current") or active_bytes)
                        )
                    except (TypeError, ValueError):
                        batch_bytes = active_bytes
                    try:
                        file_percent = (
                            float(value["percent"])
                            if value.get("percent") is not None
                            else None
                        )
                    except (TypeError, ValueError):
                        file_percent = None
                    try:
                        transfers_done = max(
                            0, int(value.get("batch_transfers_complete") or 0)
                        )
                    except (TypeError, ValueError):
                        transfers_done = 0
                    count_current = min(
                        len(records), completed_count + transfers_done
                    )
                    combined_bytes = (
                        completed_bytes + batch_bytes
                        if completed_bytes is not None
                        else None
                    )
                    overall_percent = (
                        min(100.0, combined_bytes * 100 / total_bytes)
                        if isinstance(combined_bytes, int) and total_bytes
                        else count_current * 100 / len(records)
                    )
                    raw_name = str(value.get("name") or "")
                    normalized_name = raw_name[2:] if raw_name.startswith("./") else raw_name
                    active_record = next(
                        (
                            record for record in transfer_candidates
                            if normalized_name in {
                                record["relative"], record["target_relative"], record["path"].name
                            }
                        ),
                        transfer_candidates[0],
                    )
                    item_name = str(value.get("name") or active_record["path"].name)
                    reporter.report(
                        phase="uploading",
                        message=f"Mengupload {item_name} ke rclone",
                        overall={
                            "current": count_current,
                            "total": len(records),
                            "percent": overall_percent,
                            "unit": "files",
                            "files_current": count_current,
                            "files_total": len(records),
                            "bytes_current": combined_bytes,
                            "bytes_total": total_bytes,
                        },
                        item={
                            "name": active_record["path"].name,
                            "target_path": active_record["target_path"],
                            "index": records.index(active_record) + 1,
                            "total": len(records),
                            "percent": file_percent,
                            "size_bytes": active_record["size"],
                        },
                        transfer=reporter.transfer_metrics(
                            speed_bps=(
                                value.get("batch_speed_bps")
                                if value.get("batch_speed_bps") is not None
                                else value.get("speed_bps")
                            ),
                            current_bytes=active_bytes,
                            total_bytes=active_record["size"],
                            eta_seconds=(
                                value.get("batch_eta_seconds")
                                if value.get("batch_eta_seconds") is not None
                                else value.get("eta_seconds")
                            ),
                            percent=file_percent,
                        ),
                        counters={
                            "succeeded": successes,
                            "failed": len(failures),
                            "skipped": skipped,
                        },
                    )

                if transfer_candidates:
                    runner.transfer_callback = transfer_progress
                    reporter.reset_transfer()
                    reporter.report(
                        phase="uploading",
                        message=f"Mengupload {len(transfer_candidates)} file dalam satu folder ke rclone",
                        overall={
                            "current": completed_count,
                            "total": len(records),
                            "percent": completed_count * 100 / len(records),
                            "unit": "files",
                            "files_current": completed_count,
                            "files_total": len(records),
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                        },
                        counters={"succeeded": successes, "failed": len(failures), "skipped": skipped},
                        force=True,
                    )

                with tempfile.TemporaryDirectory(
                    prefix="storage-rclone-batch-", dir=workspace
                ) as temp_dir:
                    copy_list = Path(temp_dir) / "copy-files-from0.bin"
                    verify_list = Path(temp_dir) / "verify-files-from0.bin"
                    copy_source = root
                    flat_staging = (
                        not preserve_structure
                        and any(
                            record["relative"] != record["target_relative"]
                            for record in verification_candidates
                        )
                    )
                    if flat_staging:
                        copy_source = Path(temp_dir) / "flat-source"
                        copy_source.mkdir()
                        failed_staging: list[dict[str, Any]] = []
                        for record in list(verification_candidates):
                            try:
                                os.link(
                                    record["path"],
                                    copy_source / record["target_relative"],
                                    follow_symlinks=False,
                                )
                            except OSError:
                                failed_staging.append(record)
                        for record in failed_staging:
                            verification_candidates.remove(record)
                            if record in transfer_candidates:
                                transfer_candidates.remove(record)
                                record["item"]["cleanup_status"] = (
                                    "retained_upload_failed"
                                    if transfer_mode == "move"
                                    else "not_requested"
                                )
                                persist_record(
                                    record,
                                    "failed",
                                    retryable=True,
                                    error_code="RCLONE_FLAT_STAGE_FAILED",
                                    error="File tidak dapat dipetakan ke satu folder tujuan tanpa menyalin data; sumber dipertahankan.",
                                )
                            else:
                                record["item"]["cleanup_status"] = (
                                    "retained_ambiguous"
                                    if transfer_mode == "move"
                                    else "not_requested"
                                )
                                persist_record(
                                    record,
                                    "needs_reconciliation",
                                    error_code="RCLONE_FLAT_STAGE_FAILED",
                                    error="File tidak dapat diverifikasi tanpa menyalin data; sumber dipertahankan.",
                                )
                            failures.append(record["item"])
                            completed_count += 1

                    backend_type_fn = getattr(runner, "_remote_backend_type", None)
                    if callable(backend_type_fn) and backend_type_fn(destination, config_path) == "terabox":
                        empty_records = [
                            record for record in transfer_candidates
                            if record.get("size") is not None and int(record["size"]) == 0
                        ]
                        for record in empty_records:
                            transfer_candidates.remove(record)
                            if record in verification_candidates:
                                verification_candidates.remove(record)
                            record["item"]["cleanup_status"] = (
                                "retained_upload_failed"
                                if transfer_mode == "move"
                                else "not_requested"
                            )
                            persist_record(
                                record,
                                "failed",
                                retryable=False,
                                error_code="RCLONE_EMPTY_FILE_UNSUPPORTED",
                                error="TeraBox (bclone) tidak mendukung upload file kosong (0 byte).",
                            )
                            failures.append(record["item"])
                            completed_count += 1

                    copy_files = [record["target_relative"] for record in transfer_candidates]
                    verify_files = [record["target_relative"] for record in verification_candidates]
                    copy_candidate_paths = set(copy_files)
                    if copy_files:
                        copy_list.write_bytes(
                            b"\0".join(os.fsencode(item) for item in copy_files) + b"\0"
                        )
                    verify_list.write_bytes(
                        b"\0".join(os.fsencode(item) for item in verify_files) + b"\0"
                    )
                    if transfer_candidates and self._job_cancelled(job_id):
                        raise QuickModeError("Upload dibatalkan oleh user.")
                    if transfer_candidates:
                        try:
                            remote_target, _ = runner._remote_path(destination, rclone_path)
                            copied_paths.update(runner.copy_folder(
                                copy_source,
                                remote_target,
                                config_path,
                                workspace_root=workspace,
                                config_root=config_root,
                                files_from0=copy_list,
                                expected_paths=copy_files,
                                completed_paths=copied_paths,
                            ))
                        except Exception as exc:
                            copy_error = exc
                            if (
                                isinstance(exc, RcloneError)
                                and exc.code == "RCLONE_RUNTIME_UNAVAILABLE"
                            ):
                                # The process never started, so there cannot be a
                                # partial remote result to reconcile. Avoid an
                                # unnecessary second remote command.
                                for record in transfer_candidates:
                                    item = record["item"]
                                    item["cleanup_status"] = (
                                        "retained_upload_failed"
                                        if transfer_mode == "move"
                                        else "not_requested"
                                    )
                                    persist_record(
                                        record,
                                        "failed",
                                        retryable=True,
                                        error_code=exc.code,
                                        error="Worker tidak dapat memulai proses rclone.",
                                    )
                                    failures.append(item)
                                    completed_count += 1
                                verification_candidates = [
                                    record for record in verification_candidates
                                    if record not in transfer_candidates
                                ]
                            if self._job_cancelled(job_id):
                                for record in transfer_candidates:
                                    item = record["item"]
                                    item["cleanup_status"] = (
                                        "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                                    )
                                    persist_record(
                                        record, "needs_reconciliation",
                                        error_code="RCLONE_UPLOAD_CANCELLED",
                                        error="Upload dihentikan; hasil remote belum diverifikasi.",
                                    )
                                raise QuickModeError("Upload dibatalkan oleh user.") from exc

                    verification: dict[str, Any]
                    if verification_candidates:
                        if self._job_cancelled(job_id):
                            for record in verification_candidates:
                                record["item"]["cleanup_status"] = (
                                    "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                                )
                                persist_record(
                                    record, "needs_reconciliation",
                                    error_code="RCLONE_UPLOAD_CANCELLED",
                                    error="Upload dihentikan sebelum verifikasi batch.",
                                )
                            raise QuickModeError("Upload dibatalkan oleh user.")
                        reporter.report(
                            phase="verifying",
                            message="Memeriksa nama dan ukuran seluruh file di tujuan rclone",
                            overall={
                                "current": completed_count,
                                "total": len(records),
                                "unit": "files",
                                "bytes_current": completed_bytes,
                                "bytes_total": total_bytes,
                            },
                            indeterminate=True,
                            counters={"succeeded": successes, "failed": len(failures), "skipped": skipped},
                            force=True,
                        )
                        try:
                            remote_target, _ = runner._remote_path(destination, rclone_path)
                            verification = runner.verify_folder_files(
                                copy_source,
                                remote_target,
                                config_path,
                                workspace_root=workspace,
                                config_root=config_root,
                                files_from0=verify_list,
                                expected_paths=verify_files,
                            )
                        except Exception as exc:
                            if self._job_cancelled(job_id):
                                for record in verification_candidates:
                                    record["item"]["cleanup_status"] = (
                                        "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                                    )
                                    persist_record(
                                        record, "needs_reconciliation",
                                        error_code="RCLONE_UPLOAD_CANCELLED",
                                        error="Upload dihentikan saat verifikasi batch.",
                                    )
                                raise QuickModeError("Upload dibatalkan oleh user.") from exc
                            LOGGER.warning(
                                "Could not verify rclone Storage batch %s", command_id, exc_info=True
                            )
                            verification = {
                                "complete": False, "verified": [], "missing": [],
                                "different": [], "errors": [],
                                "reason_code": str(getattr(exc, "code", "") or "RCLONE_VERIFY_UNAVAILABLE"),
                            }
                    else:
                        verification = {
                            "complete": True, "verified": [], "missing": [],
                            "different": [], "errors": [], "reason_code": "",
                        }

                verified_paths = set(verification.get("verified") or [])
                missing_paths = set(verification.get("missing") or [])
                different_paths = set(verification.get("different") or [])
                error_paths = set(verification.get("errors") or [])
                verification_reason = str(verification.get("reason_code") or "")
                for record in verification_candidates:
                    item = record["item"]
                    relative = record["target_relative"]
                    prior_status = record["prior_status"]
                    if relative in verified_paths:
                        if relative in copy_candidate_paths and relative not in copied_paths:
                            mark_skipped(record)
                            if transfer_mode == "move":
                                item["verified_name_size"] = True
                                if self._job_cancelled(job_id):
                                    item["cleanup_status"] = "retained_cancelled"
                                    persist_record(record, "skipped")
                                else:
                                    item["cleanup_status"] = self._storage_move_cleanup(
                                        record["path"], root, item.get("source_identity") or {}
                                    )
                                    persist_record(record, "skipped")
                            continue
                        item.update(
                            verified_name_size=True,
                            error_code="",
                            error="",
                            cleanup_status="pending" if transfer_mode == "move" else "not_requested",
                        )
                        if transfer_mode == "move":
                            if self._job_cancelled(job_id):
                                item["cleanup_status"] = "retained_cancelled"
                                persist_record(record, "succeeded")
                            else:
                                # Persist remote verification before unlinking so a
                                # crash can safely finish cleanup from this checkpoint.
                                persist_record(record, "succeeded")
                                item["cleanup_status"] = self._storage_move_cleanup(
                                    record["path"], root, item.get("source_identity") or {}
                                )
                                persist_record(record, "succeeded")
                        else:
                            persist_record(record, "succeeded")
                        successes += 1
                        completed_count += 1
                        if completed_bytes is not None and record["size"] is not None:
                            completed_bytes += int(record["size"])
                        else:
                            completed_bytes = None
                    elif relative in missing_paths and prior_status not in {"succeeded"}:
                        rate_limited = (
                            relative in copy_candidate_paths
                            and isinstance(copy_error, RcloneError)
                            and copy_error.code == RCLONE_RATE_LIMITED_CODE
                        )
                        item.update(
                            cleanup_status=(
                                "retained_upload_failed" if transfer_mode == "move" else "not_requested"
                            ),
                            reason_code="RCLONE_UPLOAD_NOT_PRESENT",
                            reason="Verifikasi akhir tidak menemukan nama file ini di tujuan.",
                        )
                        persist_record(
                            record, "failed", retryable=True,
                            error_code=(
                                RCLONE_RATE_LIMITED_CODE
                                if rate_limited
                                else "RCLONE_UPLOAD_NOT_PRESENT"
                            ),
                            error=(
                                "Upload dibatasi Google Drive (HTTP 429) dan verifikasi akhir memastikan file belum ada di tujuan; coba lagi setelah jeda."
                                if rate_limited
                                else (
                                    "File tidak ditemukan di tujuan setelah batch upload; file aman untuk dicoba lagi."
                                    if copy_error is None
                                    else "Upload gagal dan verifikasi akhir memastikan file tidak ada di tujuan."
                                )
                            ),
                        )
                        failures.append(item)
                        completed_count += 1
                    else:
                        if relative in different_paths:
                            if relative in copy_candidate_paths and relative not in copied_paths:
                                # --ignore-existing refused this name. A size
                                # mismatch confirms a conflict; never overwrite
                                # or delete its source in Move mode.
                                mark_skipped(record)
                                continue
                            code = "RCLONE_SIZE_MISMATCH"
                            detail = "Nama file ada di tujuan tetapi ukurannya berbeda."
                        elif relative in error_paths:
                            code = "RCLONE_VERIFY_ITEM_ERROR"
                            detail = "Rclone tidak dapat membaca metadata file tujuan."
                        else:
                            code = verification_reason or "RCLONE_VERIFY_UNAVAILABLE"
                            detail = "Hasil verifikasi akhir belum lengkap; file sumber dipertahankan."
                        item["cleanup_status"] = (
                            "retained_ambiguous" if transfer_mode == "move" else "not_requested"
                        )
                        persist_record(
                            record, "needs_reconciliation", retryable=False,
                            error_code=code, error=detail,
                        )
                        failures.append(item)
                        completed_count += 1

            # Items with a prior successful non-Move result were already final;
            # skipped records likewise never enter the final verification set.
            output_items = [output_by_path.get(record["relative"], record["item"]) for record in records]
            failures = [
                item for item in output_items
                if item.get("status") in {"failed", "needs_reconciliation"}
            ]
            skipped_items = [item for item in output_items if item.get("status") == "skipped"]
            successes = sum(item.get("status") == "succeeded" for item in output_items)
            skipped = len(skipped_items)
            ambiguous = any(item.get("status") == "needs_reconciliation" for item in failures)
            outcome = (
                "succeeded" if not failures
                else "partial_failure" if successes or skipped
                else "needs_reconciliation" if ambiguous
                else "failed"
            )
            retryable = any(item.get("retryable") is True for item in failures)
            reporter.report(
                phase=outcome,
                message=(
                    f"rclone selesai: {successes} berhasil, {skipped} dilewati, "
                    f"{len(failures)} gagal atau belum terkonfirmasi"
                ),
                overall={
                    "current": len(records), "total": len(records), "percent": 100,
                    "unit": "files", "files_current": len(records), "files_total": len(records),
                    "bytes_current": completed_bytes, "bytes_total": total_bytes,
                },
                counters={"succeeded": successes, "failed": len(failures), "skipped": skipped},
                force=True,
            )
            return {
                "outcome": outcome,
                "provider": "rclone",
                "transfer_mode": transfer_mode,
                "target_path": rclone_path,
                "total": len(records),
                "succeeded": successes,
                "skipped": skipped,
                "skipped_items": skipped_items,
                "failed": failures,
                "items": output_items,
                "retryable": retryable,
                "verification_method": "name_size",
            }
        finally:
            with self._lock:
                self._rclone_runners.pop(job_id, None)

    def _storage_sync(self, command: dict[str, Any]) -> dict[str, Any]:
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        profile = str(command.get("profile") or "").strip().lower()
        job_id = str(command.get("job_id") or "")
        try:
            channel_id = int(payload.get("channel_id") or 0)
        except (TypeError, ValueError):
            raise RuntimeError("STORAGE_SYNC_CHANNEL_INVALID") from None
        if not profile or not job_id or channel_id == 0:
            raise RuntimeError("STORAGE_SYNC_REQUEST_INVALID")
        candidate_message_ids = payload.get("_storage_sync_candidate_message_ids", [])
        if not isinstance(candidate_message_ids, list):
            raise RuntimeError("STORAGE_SYNC_CANDIDATES_INVALID")
        runtime = self.profile_manager.runtime(profile)
        runtime_channel_id = int(getattr(runtime.config, "storage_channel_id", 0) or 0)
        if runtime_channel_id != channel_id:
            raise RuntimeError("STORAGE_SYNC_CHANNEL_MISMATCH")
        target = str(
            payload.get("tdl_access_target")
            or getattr(runtime.config, "storage_channel_ref", "")
            or ""
        ).strip()
        if not target:
            raise RuntimeError("TDL_ACCESS_TARGET_UNAVAILABLE")
        client = getattr(runtime, "upload_tdl_client", None)
        exporter = getattr(client, "export_storage_history", None)
        if not callable(exporter):
            raise RuntimeError("WORKER_UPDATE_REQUIRED: TDL Storage sync export belum tersedia.")

        reporter = ProgressReporter(self.publisher, job_id)
        reporter.report(
            phase="exporting",
            message="Mengekspor seluruh riwayat channel Storage",
            indeterminate=True,
            force=True,
        )
        callback = getattr(client, "command_callback", None)

        def report_targeted_verification(current: int, total: int, _message_id: int) -> None:
            if self._job_cancelled(job_id):
                raise RuntimeError("JOB_TERMINATED: Storage sync dibatalkan saat verifikasi pesan.")
            reporter.report(
                phase="verifying_missing",
                message=f"Verifikasi ulang {current} dari {total} pesan katalog yang tidak ditemukan",
                overall={"current": current, "total": total, "unit": "catalog messages"},
                indeterminate=total == 0,
                force=current == 1 or current == total,
            )

        with runtime.upload_operation_lock:
            with tempfile.TemporaryDirectory(prefix="storage-sync-") as temp_dir:
                export_path = Path(temp_dir) / "storage-history.json"
                try:
                    if hasattr(client, "command_callback"):
                        client.command_callback = JobOwnerCommandCallback(job_id)
                    exported = exporter(
                        target,
                        export_path,
                        expected_channel_id=channel_id,
                        candidate_message_ids=candidate_message_ids,
                        verification_callback=report_targeted_verification,
                    )
                finally:
                    if hasattr(client, "command_callback"):
                        client.command_callback = callback

        if int(getattr(exported, "channel_id", 0) or 0) != channel_id:
            raise RuntimeError("STORAGE_SYNC_CHANNEL_MISMATCH")
        parsed = parse_storage_export(getattr(exported, "messages", None))
        total_messages = len(parsed.message_ids)
        batch_size = 250
        batch_count = 0
        if self._job_cancelled(job_id):
            raise RuntimeError("JOB_TERMINATED: Storage sync dibatalkan sebelum apply.")
        recognized_so_far = 0
        for offset in range(0, total_messages, batch_size):
            if self._job_cancelled(job_id):
                raise RuntimeError("JOB_TERMINATED: Storage sync dibatalkan sebelum apply.")
            batch_ids = parsed.message_ids[offset : offset + batch_size]
            id_set = set(batch_ids)
            batch_items = [
                item for item in parsed.items
                if int(item["channel_message_id"]) in id_set
            ]
            recognized_so_far += len(batch_items)
            batch_count += 1
            current = min(offset + len(batch_ids), total_messages)
            self.publisher.emit(
                job_id,
                "running",
                "storage.sync_batch",
                progress={
                    "phase": "applying",
                    "message": "Mencocokkan pesan Telegram dengan katalog Storage",
                    "overall": {"current": current, "total": total_messages, "unit": "messages"},
                },
                result={
                    "channel_id": channel_id,
                    "message_ids": batch_ids,
                    "items": batch_items,
                },
            )
            reporter.report(
                phase="applying",
                message=f"Memproses {current} dari {total_messages} pesan",
                overall={"current": current, "total": total_messages, "unit": "messages"},
                counters={"recognized": recognized_so_far},
                force=True,
            )
        if self._job_cancelled(job_id):
            raise RuntimeError("JOB_TERMINATED: Storage sync dibatalkan sebelum apply.")
        coverage = getattr(exported, "coverage", {})
        history_complete = bool(getattr(exported, "history_complete", False))
        confirmed_missing = list(
            getattr(exported, "confirmed_missing_message_ids", []) or []
        )
        verification_failed = list(
            getattr(exported, "verification_failed_message_ids", []) or []
        )
        reporter.report(
            phase="completed",
            message=(
                "Riwayat channel Storage terbukti lengkap"
                if history_complete
                else (
                    f"Pemeriksaan selesai; {len(confirmed_missing)} pesan dikonfirmasi hilang, "
                    f"{len(verification_failed)} gagal diverifikasi dan row-nya dipertahankan"
                )
            ),
            overall={"current": total_messages, "total": total_messages, "unit": "messages"},
            counters={"recognized": len(parsed.items)},
            force=True,
        )
        return {
            "channel_id": channel_id,
            "messages_scanned": total_messages,
            "items_recognized": len(parsed.items),
            "batch_count": batch_count,
            "history_complete": history_complete,
            "history_coverage": coverage if isinstance(coverage, dict) else {},
            "confirmed_missing_message_ids": confirmed_missing,
            "verification_failed_message_ids": verification_failed,
            "deleted": 0,
            "deletion_held": 0,
        }

    def _telegram_skipped_item(
        self, *, path: Path, root: Path, target_path: str, move: bool,
        size_verified: bool, source_identity: dict[str, int],
        reason_code: str, reason: str,
    ) -> dict[str, Any]:
        cleanup_status = "not_requested"
        if move:
            cleanup_status = (
                self._storage_move_cleanup(path, root, source_identity)
                if size_verified else "retained_existing_target"
            )
        return {
            "path": path.relative_to(root).as_posix(),
            "name": path.name,
            "provider": "telegram",
            "upload_status": "skipped",
            "target_path": target_path,
            "cleanup_status": cleanup_status,
            "reason_code": reason_code or "STORAGE_TARGET_EXISTS",
            "reason": reason or "File dengan nama ini sudah ada di folder tujuan; file dilewati tanpa menimpa.",
        }

    def _storage_upload(
        self,
        command: dict[str, Any],
        *,
        upload_item_callback=None,
    ) -> dict[str, Any]:
        payload = command["payload"]
        if str(payload.get("provider") or "telegram").strip().lower() == "rclone":
            return self._storage_upload_rclone(command, payload, upload_item_callback=upload_item_callback)
        storage_profile = str(command.get("profile") or self.storage_profile()).strip().lower()
        durable_batch = (
            str(command.get("kind") or "") == "storage_upload"
            and bool(command.get("command_id"))
        )
        local_profiles = {
            str(item).strip().lower()
            for item in self.profile_manager.list_profiles()
            if str(item).strip()
        }
        raw_sender_profiles = payload.get("_tdl_sender_profiles")
        preferred_profiles = [
            str(item).strip().lower()
            for item in raw_sender_profiles
            if str(item).strip()
        ] if isinstance(raw_sender_profiles, list) else []
        sender_profiles = list(dict.fromkeys(
            [profile for profile in preferred_profiles if profile in local_profiles]
            + sorted(local_profiles - set(preferred_profiles))
        ))
        if not sender_profiles:
            raise ValueError("PROFILE_SESSION_UNAVAILABLE: worker tidak memiliki profil lokal untuk upload TDL.")
        if storage_profile not in sender_profiles:
            storage_profile = sender_profiles[0]
        sender_runtimes = {
            profile: self.profile_manager.runtime(profile)
            for profile in sender_profiles
        }
        runtime = sender_runtimes.get(storage_profile)
        target_chat = str(
            payload.get("tdl_access_target")
            or (runtime.config.storage_channel_ref if runtime is not None else "")
        ).strip()
        if not target_chat:
            raise ValueError("TDL_ACCESS_TARGET_UNAVAILABLE: tujuan TDL Storage tidak tersedia.")
        reporter = ProgressReporter(self.publisher, str(command["job_id"]))
        reporter.report(
            phase="scanning",
            message="Memindai file dalam folder storage",
            indeterminate=True,
            force=True,
        )
        root = self._workspace_path(str(payload["folder_path"]))
        if not root.is_dir():
            raise ValueError(f"Folder storage tidak ditemukan: {root}")
        allowed_names = {
            str(item) for item in (payload.get("allowed_names") or []) if str(item)
        }
        photo_names = {
            str(item) for item in (payload.get("photo_names") or []) if str(item)
        }
        if bool(payload.get("root_files_only")):
            files = sorted(
                path
                for path in root.iterdir()
                if path.is_file() and not path.is_symlink()
                and (not allowed_names or path.name in allowed_names)
            )
        else:
            files = sorted(path for path in root.rglob("*") if path.is_file() and not path.is_symlink())
        retry_paths_raw = payload.get("_storage_retry_paths")
        if isinstance(retry_paths_raw, list):
            retry_paths = {
                item
                for item in retry_paths_raw
                if isinstance(item, str) and item
            }
            files = [
                path
                for path in files
                if path.relative_to(root).as_posix() in retry_paths
            ]
        preserve_structure = bool(payload.get("preserve_structure", True))
        if preserve_structure:
            for relative in storage_relative_folders(root):
                self.publisher.emit(
                    str(command["job_id"]),
                    "running",
                    "storage.folder_discovered",
                    result={
                        "destination_folder_id": payload.get("destination_folder_id"),
                        "relative_path": relative,
                        "owner_user_id": int(payload["owner_user_id"]),
                    },
                )
        if not files:
            reporter.report(
                phase="registering",
                message="Struktur folder kosong selesai dibuat",
                overall={"current": 0, "total": 0, "unit": "files", "percent": 100},
                counters={"succeeded": 0, "failed": 0},
                force=True,
            )
            return {
                "status": "uploaded",
                "batch_id": payload["batch_id"],
                "succeeded": 0,
                "failed": [],
                "total": 0,
                "provider": "telegram",
            }
        if durable_batch:
            # Round-robin records its own per-item identity before preflight.
            file_sizes = {path: path.stat().st_size for path in files}
        else:
            source_snapshots = {path: self._storage_source_identity(path) for path in files}
            file_sizes = {path: identity["size"] for path, identity in source_snapshots.items()}
        total_bytes = sum(file_sizes.values())
        failed, succeeded = [], 0
        skipped_items: list[dict[str, Any]] = []
        occupied_targets = {
            str(item).strip("/")
            for item in payload.get("_existing_storage_target_paths", [])
            if isinstance(item, str) and str(item).strip()
        }
        uploaded_items: list[dict[str, Any]] = []
        completed_bytes = 0
        verifier = self._storage_upload_verifier(str(command["job_id"]))
        pending_verifications: list[tuple[Path, str, str, str, bool, int, int, str, str, Any]] = []
        reporter.milestone(
            "phase_changed",
            progress=reporter.report(
                phase="uploading",
                message=f"Siap mengupload {len(files)} file",
                overall={
                    "current": 0,
                    "total": len(files),
                    "percent": 0,
                    "unit": "files",
                    "bytes_current": 0,
                    "bytes_total": total_bytes,
                },
                counters={"succeeded": 0, "failed": 0},
                force=True,
            ),
        )
        if durable_batch:
            return self._storage_upload_round_robin(
                command,
                payload=payload,
                files=files,
                file_sizes=file_sizes,
                total_bytes=total_bytes,
                root=root,
                preserve_structure=preserve_structure,
                photo_names=photo_names,
                sender_profiles=sender_profiles,
                sender_runtimes=sender_runtimes,
                storage_profile=storage_profile,
                target_chat=target_chat,
                reporter=reporter,
                upload_item_callback=upload_item_callback,
            )
        with self._storage_upload_lane_locks(sender_runtimes):
            if storage_profile not in sender_profiles:
                storage_profile = sender_profiles[0]
                runtime = sender_runtimes[storage_profile]
            _, decisions_by_path = self._plan_telegram_upload_preflight(
                payload=payload,
                files=files,
                file_sizes=file_sizes,
                root=root,
                preserve_structure=preserve_structure,
            )
            transfer_files: list[tuple[int, Path, PreflightDecision]] = []
            for index, path in enumerate(files, start=1):
                decision = decisions_by_path.get(path)
                if decision is not None and decision.action == "skip":
                    size = file_sizes[path]
                    completed_bytes += size
                    target_path = decision.target_rel_path or _storage_upload_target_path(
                        root, path, preserve_structure
                    )
                    skipped_item = self._telegram_skipped_item(
                        path=path, root=root, target_path=target_path,
                        move=payload.get("transfer_mode") == "move",
                        size_verified=decision.size_verified, source_identity=source_snapshots[path],
                        reason_code=decision.reason_code, reason=decision.reason,
                    )
                    skipped_items.append(skipped_item)
                    progress_payload = reporter.report(
                        phase="uploading",
                        message=f"Melewati {path.name} — sudah ada di tujuan",
                        overall={
                            "current": len(skipped_items) + len(failed),
                            "total": len(files),
                            "percent": completed_bytes * 100 / total_bytes if total_bytes else 100,
                            "unit": "files",
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                        },
                        item={
                            "name": path.name,
                            "path": skipped_item["path"],
                            "target_path": target_path,
                            "index": index,
                            "total": len(files),
                            "size_bytes": size,
                        },
                        counters={
                            "succeeded": succeeded,
                            "failed": len(failed),
                            "skipped": len(skipped_items),
                        },
                        force=True,
                    )
                    reporter.milestone(
                        "storage.item_skipped",
                        progress=progress_payload,
                        result={"item": skipped_item},
                    )
                elif decision is not None and decision.action == "preflight_failed":
                    size = file_sizes[path]
                    completed_bytes += size
                    failed.append({
                        "name": path.name,
                        "path": path.relative_to(root).as_posix(),
                        "error_code": decision.reason_code or "PREFLIGHT_TARGET_UNVERIFIED",
                        "error": decision.reason or "Target tidak dapat diperiksa saat preflight.",
                    })
                    progress_payload = reporter.report(
                        phase="uploading",
                        message=f"Preflight gagal: {path.name}",
                        overall={
                            "current": len(skipped_items) + len(failed),
                            "total": len(files),
                            "percent": completed_bytes * 100 / total_bytes if total_bytes else 100,
                            "unit": "files",
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                        },
                        item={"name": path.name, "index": index, "total": len(files), "size_bytes": size},
                        counters={"succeeded": succeeded, "failed": len(failed), "skipped": len(skipped_items)},
                        force=True,
                    )
                    reporter.milestone(
                        "item_failed",
                        progress=progress_payload,
                        error={"code": decision.reason_code, "message": decision.reason[:500], "item": path.name},
                    )
                else:
                    transfer_files.append((index, path, decision))

            with self._capture_storage_upload_output(sender_runtimes):
                for index, path, decision in transfer_files:
                    if self._job_cancelled(str(command["job_id"])):
                        raise QuickModeError("Upload dibatalkan oleh user.")
                    size = file_sizes[path]
                    target_path = (
                        decision.target_rel_path
                        if decision is not None and decision.target_rel_path
                        else _storage_upload_target_path(root, path, preserve_structure)
                    )
                    target_display_name = posixpath.basename(target_path) or path.name
                    occupied_targets.add(target_path)
                    upload_state = {"phase": "uploading"}
                    reporter.reset_transfer()

                    def upload_progress(progress) -> None:
                        if (
                            upload_state["phase"] != "uploading"
                            or not _has_transfer_telemetry(progress)
                        ):
                            return
                        transfer = reporter.tdl_transfer(progress, total_bytes=size)
                        current_bytes = int(transfer.get("bytes_current") or 0)
                        overall_bytes = min(total_bytes, completed_bytes + current_bytes)
                        reporter.report(
                            phase="uploading",
                            message=f"Mengupload {path.name}",
                            overall={
                                "current": index - 1,
                                "total": len(files),
                                "percent": (
                                    overall_bytes * 100 / total_bytes
                                    if total_bytes
                                    else None
                                ),
                                "unit": "files",
                                "bytes_current": overall_bytes,
                                "bytes_total": total_bytes,
                            },
                            item={
                                "name": path.name,
                                "index": index,
                                "total": len(files),
                                "size_bytes": size,
                                "percent": progress.percent,
                            },
                            transfer=transfer,
                            counters={
                                "succeeded": succeeded,
                                "failed": len(failed),
                            },
                            indeterminate=progress.percent is None,
                        )

                    def upload_phase(phase: str) -> None:
                        upload_state["phase"] = phase

                    try:
                        physical_upload_succeeded = False
                        counted_success = False
                        base_folder = str(
                            payload.get("destination_folder_path")
                            or payload.get("folder")
                            or ""
                        )
                        logical_folder, relative_parent = storage_logical_folder(
                            root, path, base_folder, preserve_structure
                        )
                        upload_id = str(
                            uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"tme3bot:{payload['batch_id']}:{path.relative_to(root)}",
                            )
                        )
                        caption_override = bool(payload.get("caption_override"))
                        caption = (
                            str(payload.get("caption") or "")
                            if caption_override
                            else build_storage_caption(
                                logical_folder, target_display_name, str(payload.get("keywords", ""))
                            )
                        )
                        if not caption:
                            caption = build_storage_caption(
                                logical_folder, target_display_name, str(payload.get("keywords", ""))
                            )
                        reporter.report(
                            phase="uploading",
                            message=f"Mengupload {path.name}",
                            overall={
                                "current": index - 1,
                                "total": len(files),
                                "unit": "files",
                            },
                            item={
                                "name": path.name,
                                "index": index,
                                "total": len(files),
                                "size_bytes": size,
                                "percent": 0,
                            },
                            counters={
                                "succeeded": succeeded,
                                "failed": len(failed),
                            },
                            force=True,
                        )
                        upload_kwargs = {"status_callback": upload_phase}
                        if path.name in photo_names:
                            upload_kwargs["as_photo"] = True
                        result = None
                        attempt_verification = None
                        no_progress_exhausted = False
                        for sender_index, sender_profile in enumerate(sender_profiles):
                            sender_runtime = sender_runtimes[sender_profile]
                            upload_started_at = time.time()
                            try:
                                with self._capture_tdl_progress(
                                    sender_runtime.upload_tdl_client, upload_progress
                                ):
                                    result = sender_runtime.upload_tdl_client.upload(
                                        path,
                                        target_chat,
                                        caption,
                                        **upload_kwargs,
                                    )
                                if sender_profile != storage_profile:
                                    self._append_job_log(
                                        f"[Storage] memakai profil pengirim cadangan={sender_profile} setelah penolakan izin eksplisit"
                                    )
                                    storage_profile = sender_profile
                                    runtime = sender_runtime
                                break
                            except Exception as send_error:
                                no_progress_bytes = tdl_upload_no_progress_bytes(send_error)
                                if no_progress_bytes is not None:
                                    if no_progress_bytes > 0:
                                        attempt_verification = verifier.record_upload(
                                            profile=sender_profile,
                                            chat_ref=target_chat,
                                            filename=path.name,
                                            caption=caption,
                                            uploaded_at=upload_started_at,
                                        )
                                        if attempt_verification.status == "verified":
                                            result = SimpleNamespace(
                                                message_id=attempt_verification.message_id
                                            )
                                            break
                                        if attempt_verification.error_code:
                                            raise RuntimeError(
                                                "STORAGE_UPLOAD_AMBIGUOUS: partial upload could not be checked by Export."
                                            ) from None
                                        attempt_verification.status = "not_found"
                                    if sender_index + 1 < len(sender_profiles):
                                        continue
                                    no_progress_exhausted = True
                                    break
                                denial = tdl_write_denial_code(send_error)
                                session_denial = tdl_session_denial_code(send_error)
                                access_denial = denial or session_denial
                                if access_denial:
                                    self.publisher.emit(
                                        str(command["job_id"]),
                                        "running",
                                        "tdl_access.profile_denied",
                                        result={
                                            "profile": sender_profile,
                                            "error_code": access_denial,
                                        },
                                    )
                                if access_denial and sender_index + 1 < len(sender_profiles):
                                    self._append_job_log(
                                        f"[Storage] profil pengirim ditolak={sender_profile} code={access_denial}; mencoba profil berikutnya"
                                    )
                                    continue
                                code = access_denial or "TDL_UPLOAD_FAILED"
                                raise RuntimeError(
                                    f"{code}: upload Storage tidak berhasil."
                                ) from None
                        if result is None:
                            if no_progress_exhausted:
                                raise RuntimeError(
                                    "TDL_UPLOAD_NO_PROGRESS_ALL_PROFILES: no selected profile increased transferred bytes."
                                )
                            raise RuntimeError("TDL_WRITE_FORBIDDEN: tidak ada profil yang dapat mengirim.")
                        # Telegram has accepted the file. Failures while
                        # publishing progress or registering the catalog event
                        # must not turn that physical upload into a false failure.
                        physical_upload_succeeded = True
                        verification = attempt_verification or verifier.record_upload(
                            profile=sender_profile,
                            chat_ref=target_chat,
                            filename=path.name,
                            caption=caption,
                            uploaded_at=time.time(),
                        )
                        if verification.status != "verified" or verification.message_id is None:
                            pending_verifications.append((
                                path,
                                sender_profile,
                                logical_folder,
                                relative_parent,
                                caption_override,
                                index,
                                size,
                                upload_id,
                                caption,
                                verification,
                            ))
                            completed_bytes += file_sizes[path]
                            reporter.report(
                                phase="verifying",
                                message=f"Memeriksa {path.name} melalui lane Export {sender_profile}",
                                overall={
                                    "current": index - 1,
                                    "total": len(files),
                                    "unit": "files",
                                    "bytes_current": min(total_bytes, completed_bytes),
                                    "bytes_total": total_bytes,
                                },
                                item={
                                    "name": path.name,
                                    "index": index,
                                    "total": len(files),
                                    "size_bytes": size,
                                    "profile": sender_profile,
                                    "percent": 100,
                                },
                                counters={
                                    "succeeded": succeeded,
                                    "failed": len(failed),
                                },
                                force=True,
                            )
                            continue
                        message_id = verification.message_id
                        reporter.report(
                            phase="registering",
                            message=f"Mencatat {path.name}",
                            overall={
                                "current": index - 1,
                                "total": len(files),
                                "unit": "files",
                            },
                            item={
                                "name": path.name,
                                "index": index,
                                "total": len(files),
                                "size_bytes": size,
                                "percent": 100,
                            },
                            counters={
                                "succeeded": succeeded,
                                "failed": len(failed),
                            },
                            indeterminate=True,
                            force=True,
                        )
                        size = int(file_sizes.get(path, 0))
                        item = {
                            "upload_id": upload_id,
                            "owner_user_id": int(payload["owner_user_id"]),
                            "owner_profile": str(payload["owner_profile"]),
                            "channel_id": runtime.config.storage_channel_id,
                            "channel_message_id": message_id,
                            "original_name": path.name,
                            "display_name": target_display_name,
                            "folder": logical_folder,
                            "folder_id": payload.get("destination_folder_id"),
                            "relative_folder": relative_parent,
                            "keywords": str(payload.get("keywords", "")),
                            "caption": caption,
                            "caption_override": caption_override,
                            "file_size": size,
                            "mime_type": mimetypes.guess_type(path.name)[0] or "",
                            "sha256": "",
                            "status": "active",
                            "uploaded_at": None,
                        }
                        uploaded_items.append(dict(item))
                        if upload_item_callback is not None:
                            try:
                                upload_item_callback(list(uploaded_items))
                            except Exception:
                                LOGGER.warning(
                                    "Storage upload evidence callback failed for %s",
                                    path,
                                    exc_info=True,
                                )
                        succeeded += 1
                        counted_success = True
                        completed_bytes += file_sizes[path]
                        progress_payload = reporter.report(
                            phase="registering",
                            message=f"{path.name} selesai diupload",
                            overall={
                                "current": index,
                                "total": len(files),
                                "percent": (
                                    completed_bytes * 100 / total_bytes
                                    if total_bytes
                                    else 100
                                ),
                                "unit": "files",
                                "bytes_current": completed_bytes,
                                "bytes_total": total_bytes,
                            },
                            item={
                                "name": path.name,
                                "index": index,
                                "total": len(files),
                                "size_bytes": size,
                                "percent": 100,
                            },
                            counters={
                                "succeeded": succeeded,
                                "failed": len(failed),
                            },
                            force=True,
                        )
                        reporter.milestone(
                            "storage.item_uploaded",
                            progress=progress_payload,
                            result={"item": item},
                        )
                    except Exception as exc:
                        if self._job_cancelled(str(command["job_id"])):
                            raise
                        if physical_upload_succeeded:
                            if not counted_success:
                                succeeded += 1
                                completed_bytes += file_sizes[path]
                            LOGGER.warning(
                                "Storage file %s uploaded but bookkeeping/telemetry failed; retaining success",
                                path,
                                exc_info=True,
                            )
                            continue
                        LOGGER.exception("Storage upload failed for %s", path)
                        failed.append({"name": path.name, "error": str(exc)})
                        completed_bytes += file_sizes[path]
                        progress_payload = reporter.report(
                            phase="uploading",
                            message=f"Upload gagal: {path.name}",
                            overall={
                                "current": index,
                                "total": len(files),
                                "percent": (
                                    completed_bytes * 100 / total_bytes
                                    if total_bytes
                                    else 100
                                ),
                                "unit": "files",
                                "bytes_current": completed_bytes,
                                "bytes_total": total_bytes,
                            },
                            item={
                                "name": path.name,
                                "index": index,
                                "total": len(files),
                                "size_bytes": file_sizes[path],
                            },
                            counters={
                                "succeeded": succeeded,
                                "failed": len(failed),
                            },
                            force=True,
                        )
                        reporter.milestone(
                            "item_failed",
                            progress=progress_payload,
                            error={"message": str(exc)[:500], "item": path.name},
                        )
        if pending_verifications:
            verifier.finalize()
            for (
                path,
                profile,
                logical_folder,
                relative_parent,
                caption_override,
                index,
                size,
                upload_id,
                caption,
                verification,
            ) in pending_verifications:
                if verification.status == "verified" and verification.message_id is not None:
                    runtime = sender_runtimes[profile]
                    item = {
                        "upload_id": upload_id,
                        "owner_user_id": int(payload["owner_user_id"]),
                        "owner_profile": str(payload["owner_profile"]),
                        "channel_id": runtime.config.storage_channel_id,
                        "channel_message_id": verification.message_id,
                        "original_name": path.name,
                        "display_name": path.name,
                        "folder": logical_folder,
                        "folder_id": payload.get("destination_folder_id"),
                        "relative_folder": relative_parent,
                        "keywords": str(payload.get("keywords", "")),
                        "caption": caption,
                        "caption_override": caption_override,
                        "file_size": size,
                        "mime_type": mimetypes.guess_type(path.name)[0] or "",
                        "sha256": "",
                        "status": "active",
                        "uploaded_at": None,
                    }
                    uploaded_items.append(dict(item))
                    succeeded += 1
                    if upload_item_callback is not None:
                        try:
                            upload_item_callback(list(uploaded_items))
                        except Exception:
                            LOGGER.warning(
                                "Storage upload evidence callback failed for %s",
                                path,
                                exc_info=True,
                            )
                    progress_payload = reporter.report(
                        phase="registering",
                        message=f"{path.name} terverifikasi di Telegram",
                        overall={
                            "current": index,
                            "total": len(files),
                            "percent": completed_bytes * 100 / total_bytes if total_bytes else 100,
                            "unit": "files",
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                        },
                        item={"name": path.name, "index": index, "total": len(files), "size_bytes": size, "percent": 100},
                        counters={"succeeded": succeeded, "failed": len(failed)},
                        force=True,
                    )
                    reporter.milestone(
                        "storage.item_uploaded",
                        progress=progress_payload,
                        result={"item": item},
                    )
                else:
                    failed.append({
                        "name": path.name,
                        "status": "needs_reconciliation",
                        "retryable": False,
                        "error_code": verification.error_code or "TELEGRAM_UPLOAD_NOT_VERIFIED",
                        "error": (
                            "Upload diterima TDL tetapi belum terverifikasi pada ekspor waktu; "
                            "file tidak dikirim ulang."
                        ),
                    })
                    progress_payload = reporter.report(
                        phase="needs_reconciliation",
                        message=f"Belum terverifikasi: {path.name}",
                        overall={
                            "current": index,
                            "total": len(files),
                            "percent": completed_bytes * 100 / total_bytes if total_bytes else 100,
                            "unit": "files",
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                        },
                        item={"name": path.name, "index": index, "total": len(files), "size_bytes": size, "percent": 100},
                        counters={"succeeded": succeeded, "failed": len(failed)},
                        force=True,
                    )
                    reporter.milestone(
                        "item_failed",
                        progress=progress_payload,
                        error={
                            "code": verification.error_code or "TELEGRAM_UPLOAD_NOT_VERIFIED",
                            "message": "Upload belum terverifikasi pada ekspor waktu.",
                            "item": path.name,
                        },
                    )
        reporter.report(
            phase="completed",
            message=f"Upload selesai: {succeeded} berhasil, {len(skipped_items)} dilewati, {len(failed)} gagal",
            overall={
                "current": len(files),
                "total": len(files),
                "percent": 100,
                "unit": "files",
                "bytes_current": total_bytes,
                "bytes_total": total_bytes,
            },
            counters={"succeeded": succeeded, "failed": len(failed), "skipped": len(skipped_items)},
            force=True,
        )
        return {
            "total": len(files),
            "succeeded": succeeded,
            "skipped": len(skipped_items),
            "skipped_items": skipped_items,
            "failed": failed,
            "provider": "telegram",
            "telegram_verification": TELEGRAM_UPLOAD_VERIFICATION_METHOD,
            "uploaded_items": uploaded_items,
        }

    def _storage_download(self, command: dict[str, Any]) -> dict[str, Any]:
        """Download a selected Telegram or rclone batch into Workspace safely."""
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        job_id = str(command.get("job_id") or "")
        provider = str(payload.get("provider") or "").strip().lower()
        if provider not in {"telegram", "rclone"}:
            raise _StorageDownloadFailure("STORAGE_PROVIDER_INVALID", "Sumber unduhan tidak valid.")

        try:
            destination = self._workspace_path(
                str(payload.get("destination_path") or ""), require_absolute=True
            )
        except (OSError, ValueError) as exc:
            raise _StorageDownloadFailure(
                "STORAGE_DOWNLOAD_DESTINATION_INVALID", "Folder tujuan Workspace tidak valid."
            ) from exc
        if not destination.is_dir() or destination.is_symlink():
            raise _StorageDownloadFailure(
                "STORAGE_DOWNLOAD_DESTINATION_INVALID", "Folder tujuan Workspace tidak tersedia."
            )

        if provider == "telegram":
            profile = str(command.get("profile") or "").strip().lower()
            if not profile:
                raise _StorageDownloadFailure("PROFILE_REQUIRED", "Profil Telegram belum dipilih.")
            try:
                runtime = self.profile_manager.runtime(profile)
            except Exception as exc:
                raise _StorageDownloadFailure(
                    "PROFILE_SESSION_UNAVAILABLE", "Lane Download profil tidak tersedia pada worker."
                ) from exc
            target_chat = str(payload.get("tdl_access_target") or "").strip()
            if not target_chat:
                raise _StorageDownloadFailure(
                    "TDL_ACCESS_TARGET_UNAVAILABLE", "Tujuan Telegram Storage tidak tersedia."
                )
            raw_files = payload.get("files")
            files = [item for item in raw_files if isinstance(item, dict)] if isinstance(raw_files, list) else []
            if not files:
                raise _StorageDownloadFailure("STORAGE_SELECTION_EMPTY", "Pilihan tidak berisi file.")
            client = runtime.download_tdl_client
            config_path = None
            config_root = None
        else:
            profile = ""
            runtime = None
            client = None
            raw_sources = payload.get("rclone_sources")
            sources = [item for item in raw_sources if isinstance(item, dict)] if isinstance(raw_sources, list) else []
            if not sources:
                raise _StorageDownloadFailure("STORAGE_SELECTION_EMPTY", "Pilih file atau folder rclone.")
            config_path = Path(
                getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
            ).resolve()
            config_root = Path(getattr(self.config, "profile_root", "/data")).resolve()
            rclone_destination = str(payload.get("rclone_destination") or "").strip()
            if not rclone_destination:
                raise RcloneError("Root rclone tidak tersedia.", code="RCLONE_RUNTIME_UNAVAILABLE")
            files = []

        reporter = ProgressReporter(self.publisher, job_id)
        rclone_transfer_state: dict[str, Any] = {}

        def report_rclone_transfer(transfer: dict[str, object]) -> None:
            if not rclone_transfer_state:
                return
            index = int(rclone_transfer_state.get("index") or 1)
            transfer_total = int(rclone_transfer_state.get("total") or 1)
            file_name = str(rclone_transfer_state.get("name") or transfer.get("name") or "File")
            size = rclone_transfer_state.get("size")
            try:
                current = max(0, int(transfer.get("bytes_current") or 0))
            except (TypeError, ValueError):
                current = 0
            try:
                percent = float(transfer["percent"]) if transfer.get("percent") is not None else None
            except (TypeError, ValueError):
                percent = None
            completed = int(rclone_transfer_state.get("completed_bytes") or 0)
            batch_bytes = completed + current
            batch_total = rclone_transfer_state.get("total_bytes")
            batch_percent = (
                min(100.0, batch_bytes * 100 / int(batch_total))
                if isinstance(batch_total, int) and batch_total > 0
                else ((index - 1) + (percent or 0) / 100) * 100 / transfer_total
            )
            reporter.report(
                phase="downloading",
                message=f"Mengunduh {file_name} dari rclone",
                overall={
                    "current": index - 1,
                    "total": transfer_total,
                    "percent": batch_percent,
                    "unit": "files",
                    "files_current": index - 1,
                    "files_total": transfer_total,
                    "bytes_current": batch_bytes,
                    "bytes_total": batch_total,
                },
                item={"name": file_name, "index": index, "total": transfer_total, "percent": percent, "size_bytes": size},
                transfer=reporter.transfer_metrics(
                    speed_bps=transfer.get("speed_bps"),
                    current_bytes=current,
                    total_bytes=size if isinstance(size, int) else None,
                    eta_seconds=transfer.get("eta_seconds"),
                    percent=percent,
                ),
                counters={
                    "succeeded": int(rclone_transfer_state.get("succeeded") or 0),
                    "failed": int(rclone_transfer_state.get("failed") or 0),
                },
            )

        if provider == "rclone":
            reporter.report(
                phase="listing",
                message="Membaca file pilihan dari rclone",
                indeterminate=True,
                force=True,
            )
            runner = RcloneRunner(
                log_callback=self._append_job_log,
                command_callback=self._command_callback(runtime="rclone_storage"),
                stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
                cancel_check=lambda: self._storage_download_cancelled(job_id),
                transfer_callback=report_rclone_transfer,
            )
            with self._lock:
                self._rclone_runners[job_id] = runner
            try:
                files = runner.list_download_files(
                    rclone_destination,
                    sources,
                    config_path,
                    config_root=config_root,
                )
            except RcloneError:
                raise
            except Exception as exc:
                raise RcloneError(
                    "Worker tidak dapat membaca pilihan rclone.", code="RCLONE_ACCESS_FAILED"
                ) from exc
            if not files:
                raise _StorageDownloadFailure(
                    "STORAGE_SELECTION_EMPTY", "Pilihan rclone tidak berisi file."
                )

        if len(files) > 2000:
            raise _StorageDownloadFailure(
                "STORAGE_SELECTION_TOO_LARGE", "Pilihan melebihi batas 2000 file."
            )

        total = len(files)
        file_sizes: list[int | None] = []
        for item in files:
            raw_size = item.get("file_size", item.get("size"))
            file_sizes.append(
                raw_size
                if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0
                else None
            )
        total_bytes = (
            sum(size for size in file_sizes if size is not None)
            if all(size is not None for size in file_sizes)
            else None
        )
        succeeded = 0
        failed: list[dict[str, Any]] = []
        skipped_items: list[dict[str, Any]] = []
        public_links_failed = 0
        results: list[dict[str, Any]] = []
        processed_indexes: set[int] = set()
        publish_links = payload.get("publish_public_links") is True
        public_base_url = str(payload.get("public_base_url") or "").strip()
        completed_bytes = 0

        reporter.report(
            phase="downloading",
            message=f"Menyiapkan {total} file untuk diunduh",
            overall={"current": 0, "total": total, "percent": 0, "unit": "files", "files_current": 0, "files_total": total, "bytes_total": total_bytes},
            counters={"succeeded": 0, "failed": 0, "skipped": 0},
            force=True,
        )

        # Preflight against current Workspace destination before any download starts.
        source_items: list[InventoryItem] = []
        valid_items_by_index: dict[int, tuple[dict[str, Any], str, PurePosixPath]] = {}
        for index, item in enumerate(files, start=1):
            name = str(item.get("name") or "File")[:255]
            relative = str(item.get("relative_path") or name)
            raw_parts = relative.split("/")
            relative_path = PurePosixPath(relative)
            if (
                not relative
                or relative_path.is_absolute()
                or any(part in {"", ".", ".."} for part in raw_parts)
                or any(ord(char) < 32 for char in relative)
            ):
                failed.append({
                    "name": name,
                    "relative_path": relative[:512],
                    "download_status": "failed",
                    "link_status": "not_requested" if not publish_links else "not_created",
                    "error_code": "STORAGE_DOWNLOAD_PATH_INVALID",
                })
                results.append(failed[-1])
                processed_indexes.add(index)
                continue
            valid_items_by_index[index] = (item, name, relative_path)
            source_items.append(
                InventoryItem(
                    rel_path=relative_path.as_posix(),
                    name=name,
                    kind="file",
                    size=file_sizes[index - 1],
                    metadata={"index": index},
                )
            )

        ws_scanner = getattr(self, "_workspace_inventory_scanner", None)
        target_inventory = ws_scanner(destination) if callable(ws_scanner) else scan_workspace_inventory(destination)
        ws_exact_check = getattr(self, "_workspace_exact_target_check", None)
        exact_check = (
            ws_exact_check
            if callable(ws_exact_check)
            else (lambda rel: exact_workspace_target_check(destination, rel))
        )
        preflight_plan = plan_inventory_preflight(
            source_items,
            target_inventory,
            mode="download",
            exact_target_check=exact_check,
        )
        transfer_plan: list[tuple[int, dict[str, Any], str, PurePosixPath]] = []
        for decision in preflight_plan.decisions:
            idx = int(decision.source.metadata.get("index") or 0)
            if idx not in valid_items_by_index:
                continue
            item, name, orig_rel_path = valid_items_by_index[idx]
            if decision.action == "skip":
                skipped_item = {
                    "name": name,
                    "relative_path": orig_rel_path.as_posix()[:512],
                    "target_path": decision.target_rel_path[:512],
                    "download_status": "skipped",
                    "link_status": "not_requested" if not publish_links else "not_created",
                    "reason_code": decision.reason_code or "STORAGE_TARGET_EXISTS",
                    "reason": decision.reason or "File dengan path dan ukuran sama sudah ada di tujuan; dilewati tanpa overwrite.",
                }
                skipped_items.append(skipped_item)
                results.append(skipped_item)
                processed_indexes.add(idx)
                file_size = file_sizes[idx - 1]
                if isinstance(file_size, int):
                    completed_bytes += file_size
                reporter.milestone(
                    "storage.item_skipped",
                    progress={
                        "phase": "downloading",
                        "overall": {"current": len(skipped_items) + len(failed), "total": total, "unit": "files"},
                        "item": {"name": name, "index": idx, "total": total, "percent": 100},
                        "counters": {"succeeded": succeeded, "failed": len(failed), "skipped": len(skipped_items)},
                    },
                    result={"item": skipped_item},
                )
            elif decision.action == "preflight_failed":
                failed_item = {
                    "name": name,
                    "relative_path": orig_rel_path.as_posix()[:512],
                    "download_status": "failed",
                    "link_status": "not_created" if publish_links else "not_requested",
                    "error_code": decision.reason_code or "PREFLIGHT_TARGET_UNVERIFIED",
                    "error": decision.reason or "Target tidak dapat diperiksa saat preflight.",
                }
                failed.append(failed_item)
                results.append(failed_item)
                processed_indexes.add(idx)
                reporter.milestone(
                    "storage.download_item_failed",
                    progress={
                        "phase": "downloading",
                        "overall": {"current": len(skipped_items) + len(failed), "total": total, "unit": "files"},
                        "item": {"name": name, "index": idx, "total": total},
                        "counters": {"succeeded": succeeded, "failed": len(failed), "skipped": len(skipped_items)},
                    },
                    error={"code": failed_item["error_code"], "message": failed_item["error"]},
                )
            else:
                resolved_rel_path = PurePosixPath(decision.target_rel_path or orig_rel_path.as_posix())
                transfer_plan.append((idx, item, name, resolved_rel_path))

        with tempfile.TemporaryDirectory(prefix=".storage-download-", dir=destination) as raw_staging:
            staging_root = Path(raw_staging)
            tdl_lock = runtime.download_operation_lock if provider == "telegram" else None
            lock_held = False
            if tdl_lock is not None:
                tdl_lock.acquire()
                lock_held = True
            previous_callbacks: tuple[Any, Any] | None = None
            if client is not None:
                previous_callbacks = (
                    getattr(client, "output_callback", None),
                    getattr(client, "command_callback", None),
                )
                client.output_callback = None
                client.command_callback = JobOwnerCommandCallback(job_id)
            try:
                for index, item, name, relative_path in transfer_plan:
                    if self._storage_download_cancelled(job_id):
                        break

                    target = destination.joinpath(*relative_path.parts)
                    stage = staging_root / f"{index:05d}"
                    stage.mkdir(parents=True, exist_ok=True)
                    stage_file: Path | None = None
                    item_error_code = "STORAGE_DOWNLOAD_FILE_FAILED"
                    item_error_message = "File tidak dapat diunduh dari sumber."
                    cancelled_current = False
                    file_size = file_sizes[index - 1]
                    if provider == "rclone":
                        rclone_transfer_state.update(
                            index=index,
                            total=total,
                            name=name,
                            size=file_size,
                            total_bytes=total_bytes,
                            completed_bytes=completed_bytes,
                            succeeded=succeeded,
                            failed=len(failed),
                        )
                        reporter.reset_transfer()
                    reporter.report(
                        phase="downloading",
                        message=f"Mengunduh {name}",
                        overall={
                            "current": index - 1,
                            "total": total,
                            "percent": (index - 1) * 100 / total if total else 100,
                            "unit": "files",
                            "bytes_current": completed_bytes,
                            "bytes_total": total_bytes,
                            "files_current": index - 1,
                            "files_total": total,
                        },
                        item={"name": name, "index": index, "total": total, "percent": None},
                        counters={"succeeded": succeeded, "failed": len(failed)},
                        indeterminate=True,
                        force=True,
                    )
                    try:
                        if provider == "telegram":
                            message_id = int(item.get("channel_message_id") or 0)
                            if message_id < 1:
                                raise _StorageDownloadFailure(
                                    "STORAGE_MESSAGE_ID_INVALID", "ID pesan Telegram katalog tidak valid."
                                )
                            export_path = stage / "selected-message.json"
                            exported = client.export_messages(
                                target_chat,
                                message_id,
                                export_path,
                                with_content=True,
                                end_id=message_id,
                            )
                            message_rows = getattr(exported, "messages", None)
                            if not isinstance(message_rows, list) or not any(
                                isinstance(row, dict)
                                and int(row.get("id") or 0) == message_id
                                and has_downloadable_media(row)
                                for row in message_rows
                            ):
                                raise _StorageDownloadFailure(
                                    "STORAGE_MESSAGE_MEDIA_MISSING", "Pesan Telegram tidak berisi file yang dapat diunduh."
                                )

                            def tdl_progress(progress) -> None:
                                try:
                                    transfer = reporter.tdl_transfer(
                                        progress,
                                        total_bytes=int(item.get("file_size") or 0) or None,
                                    )
                                    reporter.report(
                                        phase="downloading",
                                        message=f"Mengunduh {name}",
                                        overall={
                                            "current": index - 1,
                                            "total": total,
                                            "percent": (index - 1) * 100 / total if total else 100,
                                            "unit": "files",
                                            "bytes_current": completed_bytes,
                                            "bytes_total": total_bytes,
                                        },
                                        item={
                                            "name": name,
                                            "index": index,
                                            "total": total,
                                            "percent": getattr(progress, "percent", None),
                                        },
                                        transfer=transfer,
                                        counters={"succeeded": succeeded, "failed": len(failed)},
                                    )
                                except Exception:
                                    LOGGER.warning("Could not publish Storage download progress for %s", job_id, exc_info=True)

                            with self._capture_tdl_progress(client, tdl_progress):
                                client.download(export_path, stage)
                            media_files = [
                                path for path in stage.iterdir()
                                if path.is_file() and not path.is_symlink() and path.name != export_path.name
                            ]
                            if len(media_files) != 1:
                                raise _StorageDownloadFailure(
                                    "STORAGE_DOWNLOAD_OUTPUT_INVALID", "TDL tidak menghasilkan tepat satu file untuk item ini."
                                )
                            stage_file = media_files[0]
                        else:
                            remote_path = str(item.get("remote_path") or "").strip()
                            if not remote_path:
                                raise RcloneError("Path rclone tidak valid.", code="RCLONE_DOWNLOAD_FAILED")
                            stage_file = stage / "download.part"
                            runner.download_file(
                                remote_path,
                                stage_file,
                                config_path,
                                config_root=config_root,
                                file_name=name,
                                total_bytes=file_size,
                            )
                            if not stage_file.is_file() or stage_file.is_symlink():
                                raise RcloneError("rclone tidak menghasilkan file lokal.", code="RCLONE_DOWNLOAD_FAILED")

                        if self._storage_download_cancelled(job_id):
                            raise _StorageDownloadFailure(
                                "JOB_CANCELLED", "Unduhan dihentikan oleh operator."
                            )
                        current_parent = destination
                        for part in relative_path.parts[:-1]:
                            current_parent = current_parent / part
                            if current_parent.is_symlink():
                                raise _StorageDownloadFailure(
                                    "STORAGE_DOWNLOAD_PATH_UNSAFE", "Folder tujuan berisi symbolic link."
                                )
                            current_parent.mkdir(exist_ok=True)
                            if not current_parent.is_dir():
                                raise _StorageDownloadFailure(
                                    "STORAGE_DOWNLOAD_PATH_UNSAFE", "Path tujuan bukan folder."
                                )
                        if target.is_symlink() or target.exists():
                            raise FileExistsError
                        try:
                            os.link(stage_file, target)
                        except FileExistsError:
                            raise
                        except OSError:
                            # Exclusive creation is a safe fallback on filesystems
                            # that do not support hard links.
                            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
                            try:
                                with os.fdopen(descriptor, "wb") as output, stage_file.open("rb") as source:
                                    shutil.copyfileobj(source, output, length=1024 * 1024)
                            except Exception:
                                target.unlink(missing_ok=True)
                                raise
                        ensure_workspace_permissions(
                            target,
                            workspace_root=Path(
                                getattr(self.config, "utility_workspace_root", "/workspace")
                            ).resolve(),
                            recursive=False,
                        )
                        actual_size = target.stat().st_size
                        completed_bytes += actual_size
                        succeeded += 1
                        if provider == "rclone":
                            rclone_transfer_state.update(
                                completed_bytes=completed_bytes,
                                succeeded=succeeded,
                                failed=len(failed),
                            )
                            reporter.report(
                                phase="downloading",
                                message=f"File {name} selesai diunduh",
                                overall={
                                    "current": index,
                                    "total": total,
                                    "percent": (
                                        completed_bytes * 100 / total_bytes
                                        if total_bytes
                                        else index * 100 / total if total else 100
                                    ),
                                    "unit": "files",
                                    "files_current": index,
                                    "files_total": total,
                                    "bytes_current": completed_bytes,
                                    "bytes_total": total_bytes,
                                },
                                item={"name": name, "index": index, "total": total, "percent": 100, "size_bytes": file_size},
                                transfer=reporter.transfer_metrics(
                                    current_bytes=actual_size,
                                    total_bytes=file_size,
                                    percent=100,
                                ),
                                counters={"succeeded": succeeded, "failed": len(failed)},
                                force=True,
                            )
                        record: dict[str, Any] = {
                            "name": name,
                            "relative_path": relative_path.as_posix(),
                            "download_status": "succeeded",
                            "size": actual_size,
                            "link_status": "not_requested" if not publish_links else "failed",
                        }
                        if publish_links:
                            try:
                                link = self.create_storage_download_link(
                                    str(target),
                                    public_base_url=public_base_url,
                                    job_id=job_id,
                                    provider=provider,
                                )
                                record.update(
                                    link_status="succeeded",
                                    public_url=f"{str(link['public_base_url']).rstrip('/')}/public/download/{link['token']}",
                                    public_link_id=str(link["id"]),
                                )
                            except Exception:
                                public_links_failed += 1
                                record.update(
                                    link_status="failed",
                                    link_error_code="PUBLIC_DOWNLOAD_CREATE_FAILED",
                                )
                        results.append(record)
                    except FileExistsError:
                        if self._storage_download_cancelled(job_id):
                            cancelled_current = True
                        else:
                            item_error_code = "STORAGE_DOWNLOAD_CONFLICT"
                            item_error_message = "File tujuan sudah ada; file tidak ditimpa."
                    except RcloneError as exc:
                        if self._storage_download_cancelled(job_id):
                            cancelled_current = True
                        else:
                            item_error_code = exc.code or "RCLONE_DOWNLOAD_FAILED"
                            item_error_message = "File gagal diunduh dari rclone."
                            if item_error_code in {"RCLONE_RUNTIME_UNAVAILABLE", "RCLONE_ACCESS_FAILED"}:
                                raise
                    except _StorageDownloadFailure as exc:
                        if self._storage_download_cancelled(job_id):
                            cancelled_current = True
                        else:
                            item_error_code = exc.code
                            item_error_message = str(exc)
                            if item_error_code in {
                                "PROFILE_SESSION_UNAVAILABLE",
                                "TDL_ACCESS_TARGET_UNAVAILABLE",
                            }:
                                raise
                    except Exception as exc:
                        if self._storage_download_cancelled(job_id):
                            cancelled_current = True
                        else:
                            item_error_code = (
                                tdl_session_denial_code(exc)
                                or "STORAGE_DOWNLOAD_FILE_FAILED"
                            )
                            if item_error_code != "STORAGE_DOWNLOAD_FILE_FAILED":
                                raise _StorageDownloadFailure(
                                    item_error_code,
                                    "Sesi Telegram atau akses channel tidak lagi siap.",
                                ) from exc
                    else:
                        processed_indexes.add(index)
                        reporter.milestone(
                            "storage.download_item_completed",
                            progress={
                                "phase": "downloading",
                                "overall": {"current": index, "total": total, "unit": "files"},
                                "item": {"name": name, "index": index, "total": total, "percent": 100},
                                "counters": {"succeeded": succeeded, "failed": len(failed)},
                            },
                            result={"name": name, "download_status": "succeeded"},
                        )
                        continue

                    if cancelled_current:
                        results.append({
                            "name": name,
                            "relative_path": relative_path.as_posix(),
                            "download_status": "cancelled",
                            "link_status": "not_created" if publish_links else "not_requested",
                        })
                        processed_indexes.add(index)
                        break

                    failed_item = {
                        "name": name,
                        "relative_path": relative_path.as_posix(),
                        "download_status": "failed",
                        "link_status": "not_created" if publish_links else "not_requested",
                        "error_code": item_error_code,
                        "error": item_error_message,
                    }
                    failed.append(failed_item)
                    results.append(failed_item)
                    processed_indexes.add(index)
                    reporter.milestone(
                        "storage.download_item_failed",
                        progress={
                            "phase": "downloading",
                            "overall": {"current": index, "total": total, "unit": "files"},
                            "item": {"name": name, "index": index, "total": total},
                            "counters": {"succeeded": succeeded, "failed": len(failed)},
                        },
                        error={"code": item_error_code, "message": item_error_message},
                    )
            finally:
                if client is not None and previous_callbacks is not None:
                    client.output_callback, client.command_callback = previous_callbacks
                if lock_held:
                    tdl_lock.release()

        cancelled = self._storage_download_cancelled(job_id)
        if cancelled:
            for index, item in enumerate(files, start=1):
                if index in processed_indexes:
                    continue
                name = str(item.get("name") or "File")[:255]
                relative = str(item.get("relative_path") or name)
                results.append({
                    "name": name,
                    "relative_path": relative[:512],
                    "download_status": "cancelled",
                    "link_status": "not_created" if publish_links else "not_requested",
                })
        cancelled_items = sum(
            1 for item in results if item.get("download_status") == "cancelled"
        )
        if provider == "rclone":
            with self._lock:
                self._rclone_runners.pop(job_id, None)
        outcome = (
            "partial_failure" if failed and (succeeded or skipped_items)
            else "failed" if failed
            else "succeeded"
        )
        reporter.report(
            phase="cancelled" if cancelled else "completed",
            message=(
                f"Dibatalkan: {succeeded} file selesai, {len(skipped_items)} dilewati, {len(failed)} gagal"
                if cancelled
                else f"Unduhan selesai: {succeeded} berhasil, {len(skipped_items)} dilewati, {len(failed)} gagal"
            ),
            overall={
                "current": succeeded + len(skipped_items) + len(failed) + cancelled_items,
                "total": total,
                "percent": (succeeded + len(skipped_items) + len(failed) + cancelled_items) * 100 / total if total else 100,
                "unit": "files",
                "bytes_current": completed_bytes,
                "bytes_total": total_bytes,
            },
            counters={"succeeded": succeeded, "skipped": len(skipped_items), "failed": len(failed), "cancelled": cancelled_items},
            force=True,
        )
        return {
            "outcome": outcome,
            "provider": provider,
            "total": total,
            "succeeded": succeeded,
            "skipped": len(skipped_items),
            "skipped_items": skipped_items,
            "failed": len(failed),
            "cancelled_items": cancelled_items,
            "public_links_failed": public_links_failed,
            "cancelled": cancelled,
            "items": results,
        }

    def _storage_download_cancelled(self, job_id: str) -> bool:
        return self._job_cancelled(job_id)

    def _storage_upload_round_robin(
        self,
        command: dict[str, Any],
        *,
        payload: dict[str, Any],
        files: list[Path],
        file_sizes: dict[Path, int],
        total_bytes: int,
        root: Path,
        preserve_structure: bool,
        photo_names: set[str],
        sender_profiles: list[str],
        sender_runtimes: dict[str, Any],
        storage_profile: str,
        target_chat: str,
        reporter: ProgressReporter,
        upload_item_callback=None,
    ) -> dict[str, Any]:
        """Run one durable file at a time and rotate through Upload profiles."""
        job_id = str(command["job_id"])
        command_id = str(command["command_id"])
        command_store = getattr(self, "command_store", None)
        persist_item = getattr(command_store, "record_storage_upload_item", None)
        read_items = getattr(command_store, "storage_upload_items", None)
        if not callable(persist_item) or not callable(read_items):
            raise RuntimeError("STORAGE_CHECKPOINT_UNAVAILABLE: worker tidak dapat menyimpan hasil per file.")

        raw_attempts = payload.get("_storage_file_attempts")
        raw_attempts = raw_attempts if isinstance(raw_attempts, dict) else {}
        base_attempts: dict[str, int] = {}
        for path in files:
            relative = path.relative_to(root).as_posix()
            try:
                base_attempts[relative] = max(0, int(raw_attempts.get(relative) or 0))
            except (TypeError, ValueError):
                base_attempts[relative] = 0
        metadata: dict[str, int] = {}
        source_identities: dict[str, dict[str, int]] = {}
        results_lock = threading.RLock()
        progress_lock = threading.RLock()
        checkpoint_lock = threading.RLock()
        lanes_lock = threading.RLock()
        outcomes: dict[str, dict[str, Any]] = {}
        uploaded_by_path: dict[str, dict[str, Any]] = {}
        active_lanes = set(sender_profiles)
        last_message_id_by_profile: dict[str, int] = {}
        active_bytes: dict[str, int] = {}
        file_indexes = {
            path.relative_to(root).as_posix(): index
            for index, path in enumerate(files, start=1)
        }
        file_paths_by_relative = {
            path.relative_to(root).as_posix(): path for path in files
        }
        completed_bytes = 0
        completed_files = 0
        succeeded = 0
        failed_count = 0
        skipped_count = 0
        in_flight = 0
        active_items: dict[str, dict[str, Any]] = {}
        verifier = self._storage_upload_verifier(job_id)
        pending_verifications: list[tuple[dict[str, Any], Any, str, str, str, str, bool]] = []
        pending_verifications_lock = threading.RLock()
        next_sender: str | None = sender_profiles[0] if sender_profiles else None
        priority_task: dict[str, Any] | None = None
        lane_condition = threading.Condition(lanes_lock)

        def next_active_sender(
            profile: str, *, excluded: set[str] | None = None
        ) -> str | None:
            if not active_lanes:
                return None
            excluded = excluded or set()
            try:
                start = sender_profiles.index(profile)
            except ValueError:
                start = -1
            for offset in range(1, len(sender_profiles) + 1):
                candidate = sender_profiles[(start + offset) % len(sender_profiles)]
                if candidate in active_lanes and candidate not in excluded:
                    return candidate
            return None

        def persist(
            path: str,
            name: str,
            *,
            status: str,
            attempt: int,
            profile: str = "",
            retryable: bool = False,
            error_code: str = "",
            error_message: str = "",
            message_id: int | None = None,
            caption: str | None = None,
            result_item: dict[str, Any] | None = None,
        ) -> None:
            persist_item(
                command_id,
                path,
                file_name=name,
                status=status,
                attempt=attempt,
                profile=profile,
                retryable=retryable,
                error_code=error_code,
                error_message=error_message,
                message_id=message_id,
                caption=caption,
                result_item=result_item,
            )

        # Capture only filesystem metadata before sending. TDL streams file
        # contents; pre-hashing the whole batch delays every upload.
        tasks: deque[dict[str, Any]] = deque()
        skipped_tasks: list[dict[str, Any]] = []
        preflight_failed_tasks: list[dict[str, Any]] = []
        readable_files: list[Path] = []
        for path in files:
            relative = path.relative_to(root).as_posix()
            base_attempt = base_attempts[relative]
            persist(
                relative,
                path.name,
                status="pending",
                attempt=base_attempt,
                retryable=True,
            )
            try:
                identity = self._storage_source_identity(path)
                size = identity["size"]
                metadata[relative] = size
                source_identities[relative] = identity
                file_sizes[path] = size
                readable_files.append(path)
            except Exception:
                persist(
                    relative,
                    path.name,
                    status="failed",
                    attempt=base_attempt,
                    retryable=True,
                    error_code="STORAGE_FILE_UNREADABLE",
                    error_message="File tidak dapat dibaca sebelum dikirim.",
                )
                with results_lock:
                    completed_files += 1
                    failed_count += 1
                    outcomes[relative] = {
                        "path": relative,
                        "name": path.name,
                        "status": "failed",
                        "attempt": base_attempt,
                        "profile": "",
                        "retryable": True,
                        "error_code": "STORAGE_FILE_UNREADABLE",
                        "error": "File tidak dapat dibaca sebelum dikirim.",
                        "attempts": [],
                    }

        _, decisions_by_path = self._plan_telegram_upload_preflight(
            payload=payload,
            files=readable_files,
            file_sizes=file_sizes,
            root=root,
            preserve_structure=preserve_structure,
        )
        for path in readable_files:
            relative = path.relative_to(root).as_posix()
            base_attempt = base_attempts[relative]
            decision = decisions_by_path.get(path)
            target_path = (
                decision.target_rel_path
                if decision is not None and decision.target_rel_path
                else _storage_upload_target_path(root, path, preserve_structure)
            )
            target_display_name = posixpath.basename(target_path) or path.name
            task = {
                "path": path,
                "relative": relative,
                "target_path": target_path,
                "target_display_name": target_display_name,
                "attempt": base_attempt + 1,
                "size_verified": bool(decision.size_verified) if decision is not None else False,
                "reason_code": decision.reason_code if decision is not None else "",
                "reason": decision.reason if decision is not None else "",
            }
            if decision is not None and decision.action == "skip":
                task["attempt"] = base_attempt
                skipped_tasks.append(task)
            elif decision is not None and decision.action == "preflight_failed":
                task["attempt"] = base_attempt
                preflight_failed_tasks.append(task)
            else:
                tasks.append(task)

        def report_progress(
            *,
            phase: str,
            message: str,
            relative: str | None = None,
            name: str | None = None,
            profile: str | None = None,
            attempt: int | None = None,
            item_percent: float | None = None,
            transfer: dict[str, Any] | None = None,
            force: bool = False,
        ) -> dict[str, Any]:
            item: dict[str, Any] = {}
            if name is not None:
                item["name"] = name
            if relative is not None:
                item["path"] = relative
            if profile is not None:
                item["lane"] = profile
            if attempt is not None:
                item["attempt"] = attempt
            if item_percent is not None:
                item["percent"] = item_percent
            if relative is not None:
                selected_path = file_paths_by_relative.get(relative)
                item["index"] = file_indexes.get(relative, 0)
                item["total"] = len(files)
                item["size_bytes"] = file_sizes.get(selected_path, 0) if selected_path else 0
            with progress_lock:
                with results_lock:
                    active_item = active_items.get(relative) if relative is not None else None
                    if active_item is not None:
                        if name is not None:
                            active_item["name"] = name
                        if profile is not None:
                            active_item["profile"] = profile
                        if attempt is not None:
                            active_item["attempt"] = attempt
                        active_item["phase"] = phase
                        if item_percent is not None:
                            active_item["percent"] = item_percent
                            active_item["indeterminate"] = False
                        if transfer is not None:
                            active_item["indeterminate"] = False
                            for key in ("bytes_current", "bytes_total", "speed_bps", "eta_seconds"):
                                value = transfer.get(key)
                                if value is not None:
                                    active_item[key] = value
                    current = completed_files
                    current_bytes = completed_bytes + sum(active_bytes.values())
                    success_count = succeeded
                    failure_count = failed_count
                    skipped_total = skipped_count
                    active_items_snapshot = sorted(
                        (dict(active) for active in active_items.values()),
                        key=lambda active: (
                            str(active.get("profile") or ""),
                            str(active.get("name") or ""),
                        ),
                    )
                overall = {
                    "current": current,
                    "total": len(files),
                    "percent": current_bytes * 100 / total_bytes if total_bytes else 100,
                    "unit": "files",
                    "files_current": current,
                    "files_total": len(files),
                    "bytes_current": min(total_bytes, current_bytes),
                    "bytes_total": total_bytes,
                }
                return reporter.report(
                    phase=phase,
                    message=message,
                    overall=overall,
                    item=item,
                    transfer=transfer,
                    counters={
                        "succeeded": success_count,
                        "failed": failure_count,
                        "skipped": skipped_total,
                    },
                    extra={"active_items": active_items_snapshot},
                    force=force,
                    indeterminate=(
                        item_percent is None
                        and phase in {"sending", "resolving_message", "uploading"}
                        and bool(active_item and active_item.get("indeterminate", True))
                    ),
                )

        def finish_item(
            task: dict[str, Any],
            *,
            status: str,
            profile: str,
            retryable: bool,
            error_code: str = "",
            error_message: str = "",
            message_id: int | None = None,
            uploaded_item: dict[str, Any] | None = None,
        ) -> None:
            nonlocal completed_bytes, completed_files, succeeded, failed_count, skipped_count
            path = task["path"]
            relative = task["relative"]
            attempt = int(task.get("attempt") or 0)
            if status == "skipped":
                identity = source_identities[relative]
                uploaded_item = self._telegram_skipped_item(
                    path=path, root=root, target_path=str(task.get("target_path") or relative),
                    move=payload.get("transfer_mode") == "move",
                    size_verified=bool(task.get("size_verified")), source_identity=identity,
                    reason_code=error_code, reason=error_message,
                )
                uploaded_item["source_identity"] = identity
            elif status == "succeeded" and uploaded_item is not None:
                uploaded_item = {
                    **uploaded_item, "provider": "telegram", "upload_status": "succeeded",
                    "cleanup_status": "pending" if payload.get("transfer_mode") == "move" else "not_requested",
                    "source_identity": source_identities.get(relative, {}),
                }
            elif payload.get("transfer_mode") == "move":
                uploaded_item = {
                    "path": relative, "name": path.name, "provider": "telegram",
                    "upload_status": status,
                    "cleanup_status": "retained_ambiguous" if status == "needs_reconciliation" else "retained_upload_failed",
                    "source_identity": source_identities.get(relative, {}),
                }
            persist(
                relative,
                path.name,
                status=status,
                attempt=attempt,
                profile=profile,
                retryable=retryable,
                error_code=error_code,
                error_message=error_message,
                message_id=message_id,
                result_item=uploaded_item,
            )
            cleanup_status = "not_requested"
            if status == "skipped" and isinstance(uploaded_item, dict):
                cleanup_status = str(uploaded_item.get("cleanup_status") or cleanup_status)
            if status == "succeeded" and payload.get("transfer_mode") == "move" and uploaded_item is not None:
                cleanup_status = self._storage_move_cleanup(
                    path, root, source_identities.get(relative, {})
                )
                uploaded_item = {**uploaded_item, "cleanup_status": cleanup_status}
                persist(
                    relative, path.name, status=status, attempt=attempt, profile=profile,
                    retryable=retryable, message_id=message_id, result_item=uploaded_item,
                )
            with results_lock:
                active_bytes.pop(relative, None)
                active_items.pop(relative, None)
                completed_files += 1
                if status == "succeeded":
                    completed_bytes += int(file_sizes.get(path, 0))
                    succeeded += 1
                elif status == "skipped":
                    skipped_count += 1
                else:
                    failed_count += 1
                outcome: dict[str, Any] = {
                    "path": relative,
                    "name": path.name,
                    "status": status,
                    "attempt": attempt,
                    "profile": profile,
                    "retryable": bool(retryable),
                    "error_code": error_code,
                    "error": error_message,
                    "reason_code": error_code if status == "skipped" else "",
                    "reason": error_message if status == "skipped" else "",
                    "message_id": message_id,
                    "attempts": [],
                    "upload_status": status,
                    "cleanup_status": cleanup_status if status in {"succeeded", "skipped"} else (
                        "retained_ambiguous" if status == "needs_reconciliation" and payload.get("transfer_mode") == "move"
                        else "retained_upload_failed" if payload.get("transfer_mode") == "move"
                        else "not_requested"
                    ),
                    "source_identity": source_identities.get(relative, {}),
                }
                outcomes[relative] = outcome
                if status == "succeeded" and uploaded_item is not None:
                    uploaded_by_path[relative] = dict(uploaded_item)
            if status == "skipped" and isinstance(uploaded_item, dict):
                try:
                    self.publisher.emit(
                        job_id,
                        "running",
                        "storage.item_skipped",
                        result={"item": uploaded_item, "file": outcome},
                    )
                except Exception:
                    LOGGER.warning(
                        "Storage file %s was skipped but its item event could not be queued",
                        path.name,
                        exc_info=True,
                    )

        for task in skipped_tasks:
            finish_item(
                task,
                status="skipped",
                profile="",
                retryable=False,
                error_code=str(task.get("reason_code") or "STORAGE_TARGET_EXISTS"),
                error_message=str(task.get("reason") or "File dengan nama ini sudah ada di folder tujuan; file dilewati tanpa menimpa."),
            )
        for task in preflight_failed_tasks:
            finish_item(
                task,
                status="failed",
                profile="",
                retryable=True,
                error_code=str(task.get("reason_code") or "PREFLIGHT_TARGET_UNVERIFIED"),
                error_message=str(task.get("reason") or "Target tidak dapat diperiksa saat preflight."),
            )

        def worker_for_lane(profile: str) -> None:
            # A durable batch may use worker-local profiles discovered at
            # execution time, so the gateway cannot reserve every sender lane
            # in its static execution plan. Hold each selected profile's
            # Upload session for this lane's full lifetime; profile deletion
            # and session replacement then fail busy even between files.
            runtime = sender_runtimes[profile]
            with runtime.upload_operation_lock:
                worker_for_lane_locked(profile, runtime)

        def worker_for_lane_locked(profile: str, runtime: Any) -> None:
            nonlocal in_flight, next_sender, priority_task
            client = runtime.upload_tdl_client
            while True:
                with lane_condition:
                    while True:
                        if profile not in active_lanes:
                            return
                        if in_flight == 0 and priority_task is None and not tasks:
                            return
                        if in_flight == 0 and profile == next_sender:
                            if priority_task is not None:
                                task = priority_task
                                priority_task = None
                            else:
                                task = tasks.popleft()
                            in_flight += 1
                            break
                        lane_condition.wait()
                path = task["path"]
                relative = task["relative"]
                attempt = int(task["attempt"])
                next_sender_override: str | None = None
                verification = None
                upload_started_at = time.time()
                try:
                    if self._job_cancelled(job_id):
                        return
                    with lane_condition:
                        if profile not in active_lanes:
                            tasks.appendleft(task)
                            lane_condition.notify_all()
                            return
                    size = metadata[relative]
                    base_folder = str(
                        payload.get("destination_folder_path") or payload.get("folder") or ""
                    )
                    logical_folder, relative_parent = storage_logical_folder(
                        root, path, base_folder, preserve_structure
                    )
                    upload_id = str(
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"tme3bot:{payload['batch_id']}:{relative}",
                        )
                    )
                    target_display_name = str(task.get("target_display_name") or path.name)
                    caption_override = bool(payload.get("caption_override"))
                    caption = (
                        str(payload.get("caption") or "")
                        if caption_override
                        else build_storage_caption(
                            logical_folder, target_display_name, str(payload.get("keywords", ""))
                        )
                    )
                    if not caption:
                        caption = build_storage_caption(
                            logical_folder, target_display_name, str(payload.get("keywords", ""))
                        )
                    persist(
                        relative,
                        path.name,
                        status="sending",
                        attempt=attempt,
                        profile=profile,
                        retryable=False,
                        caption=caption,
                    )
                    with results_lock:
                        active_items[relative] = {
                            "name": path.name,
                            "profile": profile,
                            "attempt": attempt,
                            "phase": "uploading",
                            "size_bytes": size,
                            "bytes_current": 0,
                            "indeterminate": True,
                        }
                    progress = report_progress(
                        phase="uploading",
                        message=f"Mengupload {path.name} melalui lane Upload {profile}",
                        relative=relative,
                        name=path.name,
                        profile=profile,
                        attempt=attempt,
                        force=True,
                    )
                    with progress_lock:
                        reporter.milestone(
                            "storage.item_started",
                            progress=progress,
                            result={
                                "item": {
                                    "path": relative,
                                    "name": path.name,
                                    "profile": profile,
                                    "attempt": attempt,
                                }
                            },
                        )
                    phase_state = {"value": "preparing"}

                    def status_callback(phase: str) -> None:
                        mapped = {
                            "uploading": "sending",
                            "uploaded": "accepted",
                        }.get(str(phase), "sending")
                        phase_state["value"] = mapped
                        persist(
                            relative,
                            path.name,
                            status=mapped,
                            attempt=attempt,
                            profile=profile,
                            retryable=False,
                        )
                    def transfer_progress(progress_value) -> None:
                        if not _has_transfer_telemetry(progress_value):
                            return
                        with progress_lock:
                            transfer = reporter.tdl_transfer(progress_value, total_bytes=size)
                        current_bytes = int(transfer.get("bytes_current") or 0)
                        with results_lock:
                            active_bytes[relative] = current_bytes
                        report_progress(
                            phase="uploading",
                            message=f"Mengupload {path.name} melalui lane Upload {profile}",
                            relative=relative,
                            name=path.name,
                            profile=profile,
                            attempt=attempt,
                            item_percent=progress_value.percent,
                            transfer=transfer,
                        )

                    upload_kwargs: dict[str, Any] = {"status_callback": status_callback}
                    if path.name in photo_names:
                        upload_kwargs["as_photo"] = True
                    try:
                        runtime_settings = getattr(self, "runtime_settings", None)
                        operational_settings = getattr(
                            runtime_settings, "operational_settings", None
                        )
                        current_settings = (
                            operational_settings()
                            if callable(operational_settings)
                            else {}
                        )
                        upload_timeout = current_settings.get(
                            "tdl_upload_stall_timeout_seconds",
                            getattr(
                                self.config,
                                "tdl_upload_stall_timeout_seconds",
                                getattr(client, "stall_timeout_seconds", 0),
                            ),
                        )
                        if hasattr(client, "stall_timeout_seconds"):
                            client.stall_timeout_seconds = int(upload_timeout)
                        with runtime.upload_operation_lock:
                            with self._capture_tdl_output(
                                client,
                                command_callback=self._command_callback(
                                    profile=profile, runtime="upload"
                                ),
                            ):
                                with self._capture_tdl_progress(client, transfer_progress):
                                    uploaded = client.upload(
                                        path,
                                        target_chat,
                                        caption,
                                        **upload_kwargs,
                                    )
                    except TDLTransferStalledError as send_error:
                        no_progress_bytes = tdl_upload_no_progress_bytes(send_error) or 0
                        tried_profiles = list(
                            dict.fromkeys(
                                [
                                    *(
                                        str(item)
                                        for item in task.get("tried_profiles", [])
                                    ),
                                    profile,
                                ]
                            )
                        )
                        verification_error = ""
                        if no_progress_bytes > 0:
                            verification = verifier.record_upload(
                                profile=profile,
                                chat_ref=target_chat,
                                filename=path.name,
                                caption=caption,
                                uploaded_at=upload_started_at,
                            )
                            if verification.status == "verified":
                                task["tried_profiles"] = tried_profiles
                            elif verification.error_code:
                                verification.status = "unverified"
                                verification_error = verification.error_code
                            else:
                                # Export completed and found no message for this
                                # attempt, so the next sender may safely proceed.
                                verification.status = "not_found"

                        if verification is not None and verification.status == "verified":
                            # Reuse the immediate Export result below.
                            pass
                        elif verification_error:
                            terminal_status = "needs_reconciliation"
                            terminal_code = verification_error
                            terminal_message = (
                                "Upload sempat mentransfer data, tetapi Export tidak dapat "
                                "memastikan apakah file sudah masuk ke Telegram."
                            )
                            finish_item(
                                task,
                                status=terminal_status,
                                profile=profile,
                                retryable=False,
                                error_code=terminal_code,
                                error_message=terminal_message,
                            )
                            report_progress(
                                phase=terminal_status,
                                message=f"Upload {path.name} perlu ditinjau",
                                relative=relative,
                                name=path.name,
                                profile=profile,
                                attempt=attempt,
                                force=True,
                            )
                            continue
                        else:
                            candidate = next_active_sender(
                                profile, excluded=set(tried_profiles)
                            )
                            if candidate:
                                retry_task = {
                                    **task,
                                    "attempt": attempt + 1,
                                    "tried_profiles": tried_profiles,
                                }
                                with lane_condition:
                                    priority_task = retry_task
                                    next_sender_override = candidate
                                    lane_condition.notify_all()
                                retry_message = (
                                    "TDL tidak menambah byte selama batas waktu; "
                                    "mencoba profil berikutnya."
                                )
                                persist(
                                    relative,
                                    path.name,
                                    status="pending",
                                    attempt=attempt + 1,
                                    profile=profile,
                                    retryable=True,
                                    error_code="TDL_UPLOAD_NO_PROGRESS",
                                    error_message=retry_message,
                                )
                                with results_lock:
                                    active_items.pop(relative, None)
                                    active_bytes.pop(relative, None)
                                report_progress(
                                    phase="uploading",
                                    message=f"Mencoba {path.name} melalui profil {candidate}",
                                    relative=relative,
                                    name=path.name,
                                    profile=candidate,
                                    attempt=attempt + 1,
                                    force=True,
                                )
                                continue
                            timeout_seconds = max(
                                1, int(getattr(send_error, "timeout_seconds", 60) or 60)
                            )
                            terminal_code = "TDL_UPLOAD_NO_PROGRESS_ALL_PROFILES"
                            terminal_message = (
                                f"Tidak ada pertambahan byte selama {timeout_seconds} detik "
                                "pada semua profil yang dicoba; file dinyatakan gagal."
                            )
                            finish_item(
                                task,
                                status="failed",
                                profile=profile,
                                retryable=True,
                                error_code=terminal_code,
                                error_message=terminal_message,
                            )
                            progress = report_progress(
                                phase="failed",
                                message=f"Upload {path.name} gagal pada semua profil",
                                relative=relative,
                                name=path.name,
                                profile=profile,
                                attempt=attempt,
                                force=True,
                            )
                            with progress_lock:
                                reporter.milestone(
                                    "storage.item_failed",
                                    progress=progress,
                                    error={
                                        "code": terminal_code,
                                        "message": terminal_message,
                                        "item": path.name,
                                    },
                                    result={
                                        "item": {
                                            "path": relative,
                                            "name": path.name,
                                            "status": "failed",
                                            "attempt": attempt,
                                            "profile": profile,
                                            "retryable": True,
                                        }
                                    },
                                )
                            continue
                    except Exception as send_error:
                        denial = tdl_write_denial_code(send_error)
                        session_denial = tdl_session_denial_code(send_error)
                        access_denial = denial or session_denial
                        if access_denial:
                            try:
                                self.publisher.emit(
                                    job_id,
                                    "running",
                                    "tdl_access.profile_denied",
                                    result={
                                        "profile": profile,
                                        "error_code": access_denial,
                                    },
                                )
                            except Exception:
                                LOGGER.warning(
                                    "Could not publish Storage lane denial for %s",
                                    profile,
                                    exc_info=True,
                                )
                            denied_message = "Telegram menolak izin atau sesi lane Upload ini."
                            persist(
                                relative,
                                path.name,
                                status="failed",
                                attempt=attempt,
                                profile=profile,
                                retryable=True,
                                error_code=access_denial,
                                error_message=denied_message,
                            )
                            with lane_condition:
                                active_lanes.discard(profile)
                                has_alternative = bool(active_lanes)
                                if has_alternative:
                                    priority_task = {**task, "attempt": attempt + 1}
                                    next_sender = next_active_sender(profile)
                                else:
                                    next_sender = None
                                lane_condition.notify_all()
                            if has_alternative:
                                persist(
                                    relative,
                                    path.name,
                                    status="pending",
                                    attempt=attempt + 1,
                                    retryable=True,
                                    error_code=access_denial,
                                    error_message=denied_message,
                                )
                                with results_lock:
                                    active_items.pop(relative, None)
                                    active_bytes.pop(relative, None)
                                report_progress(
                                    phase="uploading",
                                    message=f"Memindahkan {path.name} ke lane Upload lain",
                                    force=True,
                                )
                            else:
                                finish_item(
                                    task,
                                    status="failed",
                                    profile=profile,
                                    retryable=True,
                                    error_code=access_denial,
                                    error_message=denied_message,
                                )
                            return
                        # TDLDataError can also mean Telegram accepted the upload
                        # but TDL could not resolve its message ID. Only a failure
                        # before TDL signals that upload has started is safe to retry.
                        definitely_not_sent = phase_state["value"] == "preparing"
                        status = "failed" if definitely_not_sent else "needs_reconciliation"
                        code = "TDL_UPLOAD_FAILED" if definitely_not_sent else "STORAGE_UPLOAD_AMBIGUOUS"
                        message = (
                            "Upload gagal sebelum Telegram menerima file."
                            if definitely_not_sent
                            else "Hasil kirim belum dapat dipastikan; file perlu rekonsiliasi sebelum Retry."
                        )
                        finish_item(
                            task,
                            status=status,
                            profile=profile,
                            retryable=definitely_not_sent,
                            error_code=code,
                            error_message=message,
                        )
                        progress = report_progress(
                            phase=status,
                            message=f"Upload {path.name} perlu ditinjau",
                            relative=relative,
                            name=path.name,
                            profile=profile,
                            attempt=attempt,
                            force=True,
                        )
                        with progress_lock:
                            reporter.milestone(
                                "storage.item_failed",
                                progress=progress,
                                error={
                                    "code": code,
                                    "message": message,
                                    "item": path.name,
                                },
                                result={
                                    "item": {
                                        "path": relative,
                                        "name": path.name,
                                        "status": status,
                                        "attempt": attempt,
                                        "profile": profile,
                                        "retryable": definitely_not_sent,
                                    }
                                },
                            )
                        continue

                    if verification is None:
                        verification = verifier.record_upload(
                            profile=profile,
                            chat_ref=target_chat,
                            filename=path.name,
                            caption=caption,
                        )
                    if verification.status != "verified":
                        persist(
                            relative,
                            path.name,
                            status="accepted",
                            attempt=attempt,
                            profile=profile,
                            retryable=False,
                            caption=caption,
                        )
                        with results_lock:
                            active_items[relative].update(
                                phase="verifying", percent=100, bytes_current=size
                            )
                        with pending_verifications_lock:
                            pending_verifications.append((
                                task,
                                verification,
                                profile,
                                logical_folder,
                                relative_parent,
                                upload_id,
                                caption_override,
                            ))
                        report_progress(
                            phase="verifying",
                            message=f"Memeriksa {path.name} melalui lane Export {profile}",
                            relative=relative,
                            name=path.name,
                            profile=profile,
                            attempt=attempt,
                            item_percent=100,
                            force=True,
                        )
                        continue

                    message_id = verification.message_id
                    if message_id is None:
                        raise RuntimeError("TELEGRAM_UPLOAD_NOT_VERIFIED")
                    item = {
                        "upload_id": upload_id,
                        "owner_user_id": int(payload["owner_user_id"]),
                        "owner_profile": str(payload["owner_profile"]),
                        "channel_id": runtime.config.storage_channel_id,
                        "channel_message_id": message_id,
                        "original_name": path.name,
                        "display_name": target_display_name,
                        "folder": logical_folder,
                        "folder_id": payload.get("destination_folder_id"),
                        "relative_folder": relative_parent,
                        "keywords": str(payload.get("keywords", "")),
                        "caption": caption,
                        "caption_override": caption_override,
                        "file_size": size,
                        "mime_type": mimetypes.guess_type(path.name)[0] or "",
                        "sha256": "",
                        "status": "active",
                        "uploaded_at": None,
                    }
                    finish_item(
                        task,
                        status="succeeded",
                        profile=profile,
                        retryable=False,
                        message_id=message_id,
                        uploaded_item=item,
                    )
                    if callable(upload_item_callback):
                        # Quick Mode uses this hook to persist physical Telegram
                        # evidence after each accepted file before the next item.
                        with checkpoint_lock:
                            with results_lock:
                                checkpoint_items = [
                                    dict(uploaded_by_path[relative_path])
                                    for relative_path in sorted(uploaded_by_path)
                                ]
                            try:
                                upload_item_callback(checkpoint_items)
                            except Exception:
                                LOGGER.warning(
                                    "Could not checkpoint Storage upload item for %s",
                                    path.name,
                                    exc_info=True,
                                )
                    progress = report_progress(
                        phase="registering",
                        message=f"{path.name} selesai diupload",
                        relative=relative,
                        name=path.name,
                        profile=profile,
                        attempt=attempt,
                        item_percent=100,
                        force=True,
                    )
                    try:
                        self.publisher.emit(
                            job_id,
                            "running",
                            "storage.item_uploaded",
                            progress=progress,
                            result={"item": item, "file": outcomes.get(relative)},
                        )
                    except Exception:
                        LOGGER.warning(
                            "Storage upload succeeded but its item event could not be queued for %s",
                            path.name,
                            exc_info=True,
                        )
                finally:
                    with lane_condition:
                        in_flight -= 1
                        next_sender = next_sender_override or next_active_sender(profile)
                        lane_condition.notify_all()

        with ThreadPoolExecutor(
            max_workers=max(1, len(sender_profiles)),
            thread_name_prefix=f"storage-{job_id[:8]}",
        ) as pool:
            futures = [pool.submit(worker_for_lane, profile) for profile in sender_profiles]
            for future in futures:
                future.result()

        # If every verified lane was rejected or rotated, the files still in
        # the FIFO are known not to have been attempted and can be retried.
        while priority_task is not None or tasks:
            task = priority_task if priority_task is not None else tasks.popleft()
            priority_task = None
            path = task["path"]
            relative = task["relative"]
            attempt = int(task["attempt"])
            finish_item(
                task,
                status="failed",
                profile="",
                retryable=True,
                error_code="STORAGE_UPLOAD_NO_LANE_AVAILABLE",
                error_message="Tidak ada lane Upload siap untuk file ini; Telegram belum menerima file.",
            )

        if pending_verifications:
            verifier.finalize()
            for (
                task,
                verification,
                profile,
                logical_folder,
                relative_parent,
                upload_id,
                caption_override,
            ) in pending_verifications:
                path = task["path"]
                relative = task["relative"]
                attempt = int(task.get("attempt") or 0)
                if verification.status == "verified" and verification.message_id is not None:
                    runtime = sender_runtimes[profile]
                    item = {
                        "upload_id": upload_id,
                        "owner_user_id": int(payload["owner_user_id"]),
                        "owner_profile": str(payload["owner_profile"]),
                        "channel_id": runtime.config.storage_channel_id,
                        "channel_message_id": verification.message_id,
                        "original_name": path.name,
                        "display_name": path.name,
                        "folder": logical_folder,
                        "folder_id": payload.get("destination_folder_id"),
                        "relative_folder": relative_parent,
                        "keywords": str(payload.get("keywords", "")),
                        "caption": str(payload.get("caption") or "") if caption_override else build_storage_caption(
                            logical_folder, path.name, str(payload.get("keywords", ""))
                        ),
                        "caption_override": caption_override,
                        "file_size": metadata.get(relative, 0),
                        "mime_type": mimetypes.guess_type(path.name)[0] or "",
                        "sha256": "",
                        "status": "active",
                        "uploaded_at": None,
                    }
                    finish_item(
                        task,
                        status="succeeded",
                        profile=profile,
                        retryable=False,
                        message_id=verification.message_id,
                        uploaded_item=item,
                    )
                    if callable(upload_item_callback):
                        with checkpoint_lock:
                            with results_lock:
                                checkpoint_items = [
                                    dict(uploaded_by_path[relative_path])
                                    for relative_path in sorted(uploaded_by_path)
                                ]
                            try:
                                upload_item_callback(checkpoint_items)
                            except Exception:
                                LOGGER.warning(
                                    "Could not checkpoint verified Storage item %s",
                                    path.name,
                                    exc_info=True,
                                )
                    progress = report_progress(
                        phase="registering",
                        message=f"{path.name} terverifikasi di Telegram",
                        relative=relative,
                        name=path.name,
                        profile=profile,
                        attempt=attempt,
                        item_percent=100,
                        force=True,
                    )
                    try:
                        self.publisher.emit(
                            job_id,
                            "running",
                            "storage.item_uploaded",
                            progress=progress,
                            result={"item": item, "file": outcomes.get(relative)},
                        )
                    except Exception:
                        LOGGER.warning(
                            "Verified Storage item event could not be queued for %s",
                            path.name,
                            exc_info=True,
                        )
                else:
                    finish_item(
                        task,
                        status="needs_reconciliation",
                        profile=profile,
                        retryable=False,
                        error_code=verification.error_code or "TELEGRAM_UPLOAD_NOT_VERIFIED",
                        error_message=(
                            "Upload selesai, tetapi nama file dan caption belum ditemukan "
                            "pada ekspor lane Export; file sumber dipertahankan dan tidak dikirim ulang."
                        ),
                    )
                    progress = report_progress(
                        phase="needs_reconciliation",
                        message=f"Belum terverifikasi: {path.name}",
                        relative=relative,
                        name=path.name,
                        profile=profile,
                        attempt=attempt,
                        item_percent=100,
                        force=True,
                    )
                    try:
                        self.publisher.emit(
                            job_id,
                            "running",
                            "storage.item_failed",
                            progress=progress,
                            error={
                                "code": verification.error_code or "TELEGRAM_UPLOAD_NOT_VERIFIED",
                                "message": "Upload diterima TDL tetapi belum terverifikasi pada ekspor waktu.",
                                "item": path.name,
                            },
                            result={
                                "item": {
                                    "path": relative,
                                    "name": path.name,
                                    "status": "needs_reconciliation",
                                    "profile": profile,
                                    "retryable": False,
                                }
                            },
                        )
                    except Exception:
                        LOGGER.warning(
                            "Unverified Storage item event could not be queued for %s",
                            path.name,
                            exc_info=True,
                        )

        result_items_raw = read_items(command_id)
        result_items = []
        for item in result_items_raw:
            result_item = {
                key: item.get(key)
                for key in (
                    "path", "name", "status", "attempt", "profile", "retryable",
                    "error_code", "error", "message_id", "attempts",
                )
            }
            uploaded_item = item.get("uploaded_item")
            if item.get("status") == "skipped" and isinstance(uploaded_item, dict):
                result_item.update({
                    "reason_code": str(item.get("error_code") or "STORAGE_TARGET_EXISTS"),
                    "reason": str(item.get("error") or "File sudah ada di folder tujuan."),
                    "target_path": uploaded_item.get("target_path"),
                    "cleanup_status": uploaded_item.get("cleanup_status"),
                })
            result_items.append(result_item)
        result_items.sort(key=lambda item: str(item.get("path") or ""))
        uploaded_items = [
            uploaded_by_path[relative]
            for relative in sorted(uploaded_by_path)
        ]
        file_succeeded = sum(item.get("status") == "succeeded" for item in result_items)
        file_skipped = sum(item.get("status") == "skipped" for item in result_items)
        failure_items = [
            item
            for item in result_items
            if item.get("status") in {"failed", "needs_reconciliation"}
        ]
        has_ambiguous = any(item.get("status") == "needs_reconciliation" for item in failure_items)
        retryable = any(
            item.get("retryable") is True and item.get("status") in {"pending", "failed"}
            for item in result_items
        )
        if not failure_items:
            outcome = "succeeded"
        elif file_succeeded:
            outcome = "partial_failure"
        elif has_ambiguous:
            outcome = "needs_reconciliation"
        else:
            outcome = "failed"

        reporter.report(
            phase=outcome,
            message=f"Upload selesai: {file_succeeded} berhasil, {file_skipped} dilewati, {len(failure_items)} belum berhasil",
            overall={
                "current": len(result_items),
                "total": len(files),
                "percent": completed_bytes * 100 / total_bytes if total_bytes else 100,
                "unit": "files",
                "files_current": len(result_items),
                "files_total": len(files),
                "bytes_current": min(total_bytes, completed_bytes),
                "bytes_total": total_bytes,
            },
            counters={"succeeded": file_succeeded, "failed": len(failure_items), "skipped": file_skipped},
            force=True,
        )
        return {
            "outcome": outcome,
            "total": len(result_items),
            "succeeded": file_succeeded,
            "skipped": file_skipped,
            "failed": failure_items,
            "items": result_items,
            "retryable": retryable,
            "provider": "telegram",
            "telegram_verification": TELEGRAM_UPLOAD_VERIFICATION_METHOD,
            "uploaded_items": uploaded_items,
        }

    def _storage_transfer(self, command: dict[str, Any]) -> dict[str, Any]:
        """Execute a cross-endpoint Storage Transfer job via StorageTransferExecutor."""
        import json as _json
        from tme3bot.worker.storage_transfer_executor import StorageTransferExecutor

        job_id = str(command.get("job_id") or "")
        payload = dict(command.get("payload") or {})
        workspace_root = Path(self.config.utility_workspace_root).resolve()
        config_path = Path(
            getattr(self.config, "rclone_config_path", "/data/.config/rclone.conf")
        ).resolve()

        import os as _os
        from contextlib import contextmanager as _contextmanager
        from tme3bot.tdl import SubprocessRunner as _SubprocessRunner, TDLTransferStalledError as _TDLTransferStalledError

        try:
            transfer_stall_timeout = max(
                30,
                int(
                    _os.environ.get("RCLONE_TRANSFER_STALL_TIMEOUT_SECONDS")
                    or getattr(self.config, "rclone_transfer_stall_timeout_seconds", 180)
                    or 180
                ),
            )
        except (TypeError, ValueError):
            transfer_stall_timeout = 180

        runner = RcloneRunner(
            log_callback=self._append_job_log,
            command_callback=self._command_callback(runtime="rclone_storage"),
            stall_timeout_seconds=getattr(self.config, "job_stall_timeout_seconds", 600),
            cancel_check=lambda: self._storage_download_cancelled(job_id),
        )

        RCLONE_TRANSFER_STALLED_CODE = "RCLONE_TRANSFER_STALLED"

        class _ParallelRcloneRunnerController:
            def __init__(self, primary: RcloneRunner, cancel_check: Callable[[], bool]) -> None:
                self.primary = primary
                self._cancel_check = cancel_check
                self._ctrl_lock = threading.Lock()
                self._pause_cond = threading.Condition(self._ctrl_lock)
                self._active_runners: dict[int, Any] = {}
                self._is_paused = False

            def _broadcast(self, method_name: str, owner_job_id: str | None) -> bool:
                with self._ctrl_lock:
                    targets = list(self._active_runners.values())
                result = bool(getattr(self.primary, method_name)(owner_job_id=owner_job_id))
                for sub in targets:
                    if sub is self.primary.runner:
                        continue
                    try:
                        result = bool(getattr(sub, method_name)(owner_job_id=owner_job_id)) or result
                    except Exception:
                        pass
                return result

            @_contextmanager
            def acquire_sub_runner(self):
                # Block newly starting legs while paused so they don't bypass pause state.
                with self._pause_cond:
                    while self._is_paused and not self._cancel_check():
                        self._pause_cond.wait(timeout=0.5)
                    # Reuse mocked runners in unit tests; create isolated SubprocessRunner
                    # instances in production so parallel destination clouds never collide.
                    sub = _SubprocessRunner() if type(self.primary.runner) is _SubprocessRunner else self.primary.runner
                    self._active_runners[id(sub)] = sub
                try:
                    yield sub
                finally:
                    with self._ctrl_lock:
                        self._active_runners.pop(id(sub), None)

            def cancel_current(self, owner_job_id: str | None = None) -> bool:
                with self._pause_cond:
                    self._is_paused = False
                    self._pause_cond.notify_all()
                return self._broadcast("cancel_current", owner_job_id)

            def pause_current(self, owner_job_id: str | None = None) -> bool:
                with self._pause_cond:
                    self._is_paused = True
                return self._broadcast("pause_current", owner_job_id)

            def resume_current(self, owner_job_id: str | None = None) -> bool:
                with self._pause_cond:
                    self._is_paused = False
                    self._pause_cond.notify_all()
                return self._broadcast("resume_current", owner_job_id)

        runner_controller = _ParallelRcloneRunnerController(runner, lambda: self._storage_download_cancelled(job_id))
        with self._lock:
            self._rclone_runners[job_id] = runner_controller

        cancel_fn = lambda: self._storage_download_cancelled(job_id)
        append_log_fn = self._append_job_log

        class _LiveRcloneAdapter:
            def __init__(self) -> None:
                self._progress_local = threading.local()
                self._storage_download_cancelled_fn = cancel_fn
                self._append_log_fn = append_log_fn

            def set_progress_callback(self, cb: Callable[[dict[str, Any]], None] | None) -> None:
                self._progress_local.callback = cb

            def _get_progress_callback(self) -> Callable[[dict[str, Any]], None] | None:
                return getattr(self._progress_local, "callback", None)

            @staticmethod
            def _extract_error_detail(res_or_exc: Any, secrets: tuple[str, ...] = ()) -> str:
                from tme3bot.command_audit import sanitize_text

                raw_stdout = str(getattr(res_or_exc, "stdout", "") or "")
                raw_stderr = str(getattr(res_or_exc, "stderr", "") or "")
                detail = ""
                for line in reversed((raw_stdout + "\n" + raw_stderr).splitlines()):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = _json.loads(line)
                    except (TypeError, ValueError):
                        obj = None
                    if isinstance(obj, dict):
                        stats = obj.get("stats")
                        if isinstance(stats, dict) and stats.get("lastError"):
                            detail = str(stats["lastError"]).strip()
                            break
                        if str(obj.get("level") or "").lower() == "error" and obj.get("msg"):
                            detail = str(obj["msg"]).strip()
                            break
                        msg = str(obj.get("msg") or "").strip()
                        if msg.lower().startswith("failed to "):
                            detail = msg
                            break
                if not detail:
                    for line in reversed(raw_stderr.splitlines()):
                        cleaned = line.strip()
                        if cleaned:
                            detail = cleaned
                            break
                if detail:
                    detail = sanitize_text(detail, secrets)[:280]
                return detail

            @staticmethod
            def _format_transfer_error(detail: str) -> str:
                if not detail:
                    return "Worker tidak dapat menjalankan operasi rclone."
                if "jstoken not found" in detail.lower():
                    return (
                        "TeraBox gagal mengambil jsToken (perbarui full cookie TeraBox "
                        f"atau coba worker lain): {detail}"
                    )
                return f"Transfer rclone gagal: {detail}"

            @staticmethod
            def _is_tor_fallback_eligible(detail: str, code: str) -> bool:
                import re as _re

                if code in {RCLONE_RATE_LIMITED_CODE, RCLONE_TRANSFER_STALLED_CODE}:
                    return True
                lowered = detail.lower()
                if _re.search(r"\b(?:http\s+429|429\s+too\s+many|unexpected\s+eof|\beof)\b", lowered):
                    return True
                markers = (
                    "jstoken not found",
                    "too many requests",
                    "rate limit",
                    "ratelimit",
                    "userratelimitexceeded",
                    "connection reset",
                    "broken pipe",
                    "timeout",
                    "timed out",
                    "temporary failure",
                    "tls handshake",
                    "stalled",
                    "macet",
                    "0 b/s",
                    "kecepatan 0",
                    "no byte progress",
                )
                return any(m in lowered for m in markers)

            def _run_with_tor_fallback(
                self,
                cmd: list[str],
                *,
                label: str,
                allow_not_found: bool = False,
                with_transfer_progress: bool = False,
                enable_zero_speed_watchdog: bool = False,
                file_name: str = "",
                file_size: int | None = None,
            ) -> str | None:
                from urllib.parse import quote
                from tme3bot.command_audit import sanitize_text

                def _exec_once(
                    *,
                    log_prefix: str,
                    env: dict[str, str] | None = None,
                    secrets: tuple[str, ...] = (),
                ) -> tuple[str | None, bool, str, str, BaseException | None]:
                    base_log = runner.log_callback
                    if base_log is not None:
                        def _scrubbed(line: str, _cb=base_log, _sec=secrets) -> None:
                            _cb(sanitize_text(line, _sec))
                        effective_log: Callable[[str], None] | None = _scrubbed
                    else:
                        effective_log = None
                    if with_transfer_progress:
                        output_cb = RcloneRunner._transfer_log_callback(
                            self._get_progress_callback(),
                            file_name=file_name,
                            file_size=file_size,
                            log_callback=effective_log,
                        )
                    else:
                        output_cb = effective_log
                    run_kwargs: dict[str, Any] = {
                        "log_prefix": log_prefix,
                        "output_callback": output_cb,
                        "stall_timeout_seconds": runner.stall_timeout_seconds,
                        "command_callback": runner.command_callback,
                    }
                    if env is not None:
                        run_kwargs["env"] = env
                    try:
                        with runner_controller.acquire_sub_runner() as active_sub_runner:
                            if (
                                enable_zero_speed_watchdog
                                and transfer_stall_timeout > 0
                                and isinstance(active_sub_runner, _SubprocessRunner)
                            ):
                                run_kwargs["transfer_stall_timeout_seconds"] = transfer_stall_timeout
                                run_kwargs["transfer_bytes_parser"] = RcloneRunner._parse_json_transfer_bytes
                            res = active_sub_runner.run(cmd, **run_kwargs)
                    except _TDLTransferStalledError as exc:
                        stall_detail = (
                            f"Transfer rclone macet (kecepatan 0 B/s tanpa progres selama "
                            f"{transfer_stall_timeout} detik)"
                        )
                        return None, False, stall_detail, RCLONE_TRANSFER_STALLED_CODE, exc
                    except TDLCommandError as exc:
                        err_code = runner._upload_error_code(exc, default="RCLONE_ACCESS_FAILED")
                        return None, False, self._extract_error_detail(exc, secrets), err_code, exc
                    except (TDLStalledError, OSError) as exc:
                        fallback_detail = self._extract_error_detail(exc, secrets) or sanitize_text(str(exc), secrets)[:200]
                        err_code = RCLONE_TRANSFER_STALLED_CODE if isinstance(exc, TDLStalledError) else "RCLONE_ACCESS_FAILED"
                        return None, False, fallback_detail, err_code, exc
                    if res.returncode == 0:
                        return str(getattr(res, "stdout", "") or ""), False, "", "", None
                    if allow_not_found:
                        combined = (
                            f"{getattr(res, 'stderr', '') or ''}\n{getattr(res, 'stdout', '') or ''}"
                        ).lower()
                        if res.returncode in {3, 4} or any(
                            marker in combined
                            for marker in ("directory not found", "object not found")
                        ):
                            return None, True, "", "", None
                    err_code = runner._upload_error_code(res, default="RCLONE_ACCESS_FAILED")
                    return None, False, self._extract_error_detail(res, secrets), err_code, None

                stdout, confirmed_absent, detail, err_code, cause = _exec_once(log_prefix="rclone-transfer")
                if confirmed_absent:
                    return None
                if stdout is not None:
                    return stdout

                if self._is_tor_fallback_eligible(detail, err_code) and not self._storage_download_cancelled_fn():
                    ready_fn = getattr(RcloneRunner, "_ready_tor_proxy_targets", None)
                    build_env_fn = getattr(RcloneRunner, "_build_tor_proxy_env", None)
                    newnym_fn = getattr(RcloneRunner, "_request_tor_newnym", None)
                    targets, all_hosts = (
                        ready_fn(cancel_check=self._storage_download_cancelled_fn)
                        if callable(ready_fn)
                        else ([], [])
                    )
                    if targets and callable(build_env_fn):
                        total_targets = len(targets)
                        used_hosts: set[str] = set()
                        for idx, target in enumerate(targets, start=1):
                            if self._storage_download_cancelled_fn():
                                break
                            if target.host in used_hosts and callable(newnym_fn):
                                try:
                                    newnym_fn(target.host, target.readyz_port)
                                except Exception:
                                    pass
                            used_hosts.add(target.host)
                            self._append_log_fn(
                                f"[TRANSFER] Direct gagal ({detail or err_code}); mencoba fallback via Tor "
                                f"{target.host}:{target.proxy_port} (percobaan {idx}/{total_targets}) untuk {label}"
                            )
                            raw_token = str(getattr(target, "token", "") or "")
                            proxy_env = build_env_fn(target.host, target.proxy_port, raw_token, all_hosts)
                            secrets = (raw_token, quote(raw_token, safe="")) if raw_token else ()
                            tor_stdout, tor_absent, tor_detail, tor_code, tor_cause = _exec_once(
                                log_prefix="rclone-transfer-tor",
                                env=proxy_env,
                                secrets=secrets,
                            )
                            if tor_absent:
                                return None
                            if tor_stdout is not None:
                                self._append_log_fn(
                                    f"[TRANSFER] Fallback via Tor {target.host}:{target.proxy_port} berhasil untuk {label}."
                                )
                                return tor_stdout
                            detail = tor_detail or detail
                            err_code = tor_code or err_code
                            cause = tor_cause
                            if not self._is_tor_fallback_eligible(detail, err_code):
                                break

                raise RcloneError(
                    self._format_transfer_error(detail),
                    code=err_code or "RCLONE_ACCESS_FAILED",
                ) from cause

            def _run(self, subargs: list[str]) -> str:
                cmd = ["rclone", *subargs, "--config", str(config_path)]
                out = self._run_with_tor_fallback(cmd, label=subargs[0] if subargs else "rclone")
                return out or ""

            def _run_transfer(
                self,
                subargs: list[str],
                *,
                file_name: str,
                file_size: int | None = None,
                enable_zero_speed_watchdog: bool = True,
            ) -> str:
                extra_timeout_args: list[str] = []
                if "--contimeout" not in subargs:
                    extra_timeout_args.extend(["--contimeout", "60s"])
                if enable_zero_speed_watchdog and "--timeout" not in subargs:
                    extra_timeout_args.extend(["--timeout", f"{transfer_stall_timeout}s"])
                cmd = [
                    "rclone",
                    *subargs,
                    *extra_timeout_args,
                    "--stats",
                    "2s",
                    "--stats-log-level",
                    "NOTICE",
                    "--use-json-log",
                    "--config",
                    str(config_path),
                ]
                out = self._run_with_tor_fallback(
                    cmd,
                    label=file_name or "transfer",
                    with_transfer_progress=True,
                    enable_zero_speed_watchdog=enable_zero_speed_watchdog,
                    file_name=file_name,
                    file_size=file_size,
                )
                return out or ""

            def _run_allow_not_found(self, subargs: list[str]) -> str | None:
                cmd = ["rclone", *subargs, "--config", str(config_path)]
                return self._run_with_tor_fallback(
                    cmd,
                    label=subargs[-1] if subargs else "stat",
                    allow_not_found=True,
                )

            def list_files(
                self,
                remote: str,
                path: str,
                *,
                recursive: bool = True,
                allow_missing: bool = False,
            ) -> list[dict[str, Any]]:
                target = f"{remote}:{path}" if path else f"{remote}:"
                args = ["lsjson", target]
                if recursive:
                    args.append("-R")
                else:
                    args.extend(["--max-depth", "1"])
                if allow_missing:
                    stdout = self._run_allow_not_found(args)
                    if stdout is None:
                        return []
                else:
                    stdout = self._run(args)
                raw = _json.loads(stdout) if stdout.strip() else []
                norm_base = path.strip("/")
                entries: list[dict[str, Any]] = []
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    rel_item_path = str(item.get("Path") or item.get("Name") or "").lstrip("/")
                    full_path = (
                        f"{norm_base}/{rel_item_path}"
                        if (norm_base and rel_item_path)
                        else (rel_item_path or norm_base)
                    )
                    entries.append(
                        {
                            "path": full_path,
                            "name": str(item.get("Name") or ""),
                            "size": int(item.get("Size") or 0),
                            "is_dir": bool(item.get("IsDir")),
                        }
                    )
                return entries

            def stat_file(self, remote: str, path: str) -> dict[str, Any] | None:
                target = f"{remote}:{path}"
                stdout = self._run_allow_not_found(["lsjson", "--stat", target])
                if not stdout or not stdout.strip():
                    return None
                entry = _json.loads(stdout)
                if not isinstance(entry, dict):
                    return None
                return {
                    "path": path,
                    "name": str(entry.get("Name") or Path(path).name),
                    "size": int(entry.get("Size") or 0),
                }

            def copy_server_side(
                self,
                src_remote: str,
                src_path: str,
                dst_remote: str,
                dst_path: str,
                *,
                across_configs: bool = False,
            ) -> None:
                args = ["copyto", f"{src_remote}:{src_path}", f"{dst_remote}:{dst_path}"]
                if across_configs:
                    args.append("--server-side-across-configs")
                self._run_transfer(args, file_name=Path(src_path).name, enable_zero_speed_watchdog=False)

            def copy_relay(
                self,
                src_remote: str,
                src_path: str,
                dst_remote: str,
                dst_path: str,
            ) -> None:
                self._run_transfer(
                    [
                        "copyto",
                        "--disable",
                        "Copy",
                        f"{src_remote}:{src_path}",
                        f"{dst_remote}:{dst_path}",
                    ],
                    file_name=Path(src_path).name,
                )

            def download_to_local(self, remote: str, remote_path: str, local_path: Path) -> None:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                self._run_transfer(["copyto", f"{remote}:{remote_path}", str(local_path)], file_name=Path(remote_path).name)
                ensure_workspace_permissions(local_path, workspace_root=workspace_root, recursive=False)

            def upload_from_local(self, local_path: Path, remote: str, remote_path: str) -> None:
                size = local_path.stat().st_size if local_path.exists() else None
                self._run_transfer(["copyto", str(local_path), f"{remote}:{remote_path}"], file_name=local_path.name, file_size=size)

            def delete_file(self, remote: str, remote_path: str) -> None:
                self._run(["deletefile", f"{remote}:{remote_path}"])

        def _emit_progress(progress: dict[str, Any]) -> None:
            self.publisher.emit(
                job_id,
                "running",
                "storage.transfer_progress",
                progress=progress,
            )

        telegram_adapter = getattr(self, "_storage_transfer_telegram_adapter", None)
        has_telegram_dest = any(
            isinstance(dest, dict) and str(dest.get("kind") or "").strip().lower() == "telegram"
            for dest in (payload.get("destinations") or [])
        )
        source = payload.get("source")
        has_telegram_source = (
            isinstance(source, dict)
            and str(source.get("kind") or "").strip().lower() == "telegram"
        )
        if telegram_adapter is None and (has_telegram_dest or has_telegram_source):
            import mimetypes as _mimetypes
            import uuid as _uuid
            from tme3bot.worker.telegram_transfer_reader import (
                LiveTelegramTransferReader,
                TelegramTransferReaderAdapter,
            )

            local_profiles = {
                str(item).strip().lower()
                for item in self.profile_manager.list_profiles()
                if str(item).strip()
            }
            raw_sender_profiles = payload.get("_tdl_sender_profiles")
            preferred_profiles = (
                [
                    str(item).strip().lower()
                    for item in raw_sender_profiles
                    if str(item).strip()
                ]
                if isinstance(raw_sender_profiles, list)
                else []
            )
            sender_profiles = list(
                dict.fromkeys(
                    [profile for profile in preferred_profiles if profile in local_profiles]
                    + sorted(local_profiles - set(preferred_profiles))
                )
            )
            if not sender_profiles:
                raise ValueError(
                    "PROFILE_SESSION_UNAVAILABLE: worker tidak memiliki profil lokal untuk upload TDL."
                )
            sender_runtimes = {
                profile: self.profile_manager.runtime(profile)
                for profile in sender_profiles
            }
            first_runtime = sender_runtimes.get(sender_profiles[0])
            target_chat = str(
                payload.get("tdl_access_target")
                or (first_runtime.config.storage_channel_ref if first_runtime is not None else "")
            ).strip()
            if not target_chat:
                raise ValueError(
                    "TDL_ACCESS_TARGET_UNAVAILABLE: tujuan TDL Storage tidak tersedia."
                )
            try:
                expected_channel_id = int(
                    getattr(first_runtime.config, "storage_channel_id", 0) or 0
                )
            except (AttributeError, TypeError, ValueError):
                expected_channel_id = 0
            if expected_channel_id == 0:
                expected_channel_id = channel_chat_id(target_chat)
            if expected_channel_id == 0:
                raise ValueError(
                    "TDL_ACCESS_TARGET_UNAVAILABLE: ID channel Storage tidak tersedia."
                )
            telegram_reader = LiveTelegramTransferReader(
                runtimes=sender_runtimes,
                profiles=sender_profiles,
                target_chat=target_chat,
                expected_channel_id=expected_channel_id,
                command_callback=JobOwnerCommandCallback(job_id),
                cancel_check=cancel_fn,
            )
            owner_user_id = int(payload.get("owner_user_id") or 0)
            owner_profile = str(payload.get("owner_profile") or sender_profiles[0])
            rotation_lock = threading.RLock()
            rotation_cursor = {"idx": 0}

            owner_self = self

            class _LiveTelegramTransferAdapter(TelegramTransferReaderAdapter):
                def __init__(self) -> None:
                    super().__init__(telegram_reader)

                def upload_item(
                    self,
                    local_path: Path,
                    *,
                    folder_id: int | None,
                    folder_path: str,
                    display_name: str,
                    keywords: str = "",
                ) -> dict[str, Any]:
                    norm_fp = normalize_relative_path(folder_path)
                    caption = build_storage_caption(norm_fp, display_name, keywords)
                    size = int(local_path.stat().st_size) if local_path.exists() else 0
                    with rotation_lock:
                        start_idx = rotation_cursor["idx"] % len(sender_profiles)
                        rotation_cursor["idx"] = (start_idx + 1) % len(sender_profiles)
                    ordered = [
                        sender_profiles[(start_idx + offset) % len(sender_profiles)]
                        for offset in range(len(sender_profiles))
                    ]
                    last_err: Exception | None = None
                    used_profile = ordered[0]
                    upload_result = None
                    used_runtime = None
                    for offset, sender_profile in enumerate(ordered):
                        used_profile = sender_profile
                        used_runtime = sender_runtimes[sender_profile]
                        slot = ((start_idx + offset) % len(sender_profiles)) + 1
                        append_log_fn(
                            f"[TRANSFER] Telegram upload profil={sender_profile} "
                            f"(rotasi {slot}/{len(sender_profiles)}): {display_name}"
                        )
                        try:
                            with used_runtime.upload_operation_lock:
                                upload_result = used_runtime.upload_tdl_client.upload(
                                    local_path,
                                    target_chat,
                                    caption,
                                )
                            break
                        except Exception as exc:
                            last_err = exc
                            if cancel_fn():
                                raise
                            access_code = tdl_write_denial_code(exc) or tdl_session_denial_code(exc)
                            if access_code:
                                owner_self.publisher.emit(
                                    job_id,
                                    "running",
                                    "tdl_access.profile_denied",
                                    result={
                                        "profile": sender_profile,
                                        "error_code": access_code,
                                    },
                                )
                            if access_code and offset + 1 < len(ordered):
                                append_log_fn(
                                    f"[TRANSFER] profil={sender_profile} ditolak ({access_code}); "
                                    f"mencoba profil berikutnya"
                                )
                                continue
                            raise
                    if upload_result is None or used_runtime is None:
                        raise RuntimeError(str(last_err or "Upload Telegram gagal."))
                    message_id = int(getattr(upload_result, "message_id", 0) or 0)
                    upload_id = str(_uuid.uuid4())
                    item = {
                        "upload_id": upload_id,
                        "owner_user_id": owner_user_id,
                        "owner_profile": owner_profile,
                        "channel_id": (
                            int(getattr(used_runtime.config, "storage_channel_id", 0) or 0)
                            or expected_channel_id
                        ),
                        "channel_message_id": message_id,
                        "original_name": local_path.name,
                        "display_name": display_name,
                        "folder": norm_fp,
                        "folder_id": folder_id,
                        "relative_folder": norm_fp if folder_id is None else "",
                        "keywords": keywords,
                        "caption": caption,
                        "file_size": size,
                        "mime_type": _mimetypes.guess_type(local_path.name)[0] or "",
                        "sha256": "",
                        "status": "active",
                        "uploaded_at": None,
                    }
                    owner_self.publisher.emit(
                        job_id,
                        "running",
                        "storage.item_uploaded",
                        result={"item": item},
                    )
                    record = {
                        "folder_path": norm_fp,
                        "display_name": display_name,
                        "name": display_name,
                        "size": size,
                        "item_id": upload_id,
                        "message_id": message_id,
                        "channel_message_id": message_id,
                        "sender_profile": used_profile,
                    }
                    telegram_reader.record_uploaded(record)
                    return record

            telegram_adapter = _LiveTelegramTransferAdapter()

        try:
            executor = StorageTransferExecutor(
                workspace_root=workspace_root,
                rclone=_LiveRcloneAdapter(),
                telegram=telegram_adapter,
                emit_progress=_emit_progress,
                is_cancelled=cancel_fn,
                log_fn=self._append_job_log,
            )
            return executor.execute(job_id, payload)
        finally:
            with self._lock:
                if self._rclone_runners.get(job_id) is runner_controller:
                    self._rclone_runners.pop(job_id, None)
