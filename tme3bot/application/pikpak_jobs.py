"""Async PikPak download job orchestration and Activity synchronization."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from tme3bot.domain.models import DomainError, Job, JobEvent, JobStatus, utc_now

LOGGER = logging.getLogger(__name__)

_SYNC_LOCK = threading.Lock()
_LAST_WORKER_SYNC: dict[str, float] = {}


def account_label_map(service: Any) -> dict[str, str]:
    """Return mapping of PikPak account_id -> human-readable label/name/email."""
    if service is None:
        return {}
    try:
        data = service.list_accounts()
    except Exception:
        return {}
    items = data if isinstance(data, list) else (data.get("items") if isinstance(data, dict) else [])
    mapping: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        acc_id = str(item.get("id") or "").strip()
        if not acc_id:
            continue
        label = (
            str(item.get("label") or "").strip()
            or str(item.get("name") or "").strip()
            or str(item.get("email") or "").strip()
            or acc_id
        )
        mapping[acc_id] = label
    return mapping


def _job_store(context: Any) -> Any:
    control_plane = getattr(context, "control_plane", None)
    return getattr(control_plane, "jobs", None)


def _next_sequence(store: Any, job: Job) -> int:
    try:
        events = store.events(job.id)
        max_event_seq = max((int(e.sequence) for e in events), default=0)
    except Exception:
        max_event_seq = 0
    return max(int(getattr(job, "progress_sequence", 0) or 0), max_event_seq) + 1


def _append_state(
    store: Any,
    job_id: str,
    target_status: JobStatus,
    event_type: str,
    *,
    progress: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> Job | None:
    job = store.get(job_id)
    if job is None or job.status.terminal:
        return job
    if job.status == JobStatus.PAUSED and target_status == JobStatus.RUNNING:
        seq = _next_sequence(store, job)
        job, _ = store.append_event(
            JobEvent(
                job_id=job.id,
                sequence=seq,
                status=JobStatus.QUEUED,
                event_type="pikpak.resuming",
                progress=progress or job.progress,
            )
        )
    seq = _next_sequence(store, job)
    updated, _ = store.append_event(
        JobEvent(
            job_id=job.id,
            sequence=seq,
            status=target_status,
            event_type=event_type,
            progress=progress if progress is not None else dict(job.progress or {}),
            result=result,
            error=error,
        )
    )
    return updated


def _batch_to_progress(batch: dict[str, Any], *, account_label: str) -> dict[str, Any]:
    total_files = int(batch.get("total_files") or 0)
    total_folders = int(batch.get("total_folders") or 0)
    done_tasks = int(batch.get("done_tasks") or 0)
    total_bytes = int(batch.get("total_bytes") or 0)
    completed_bytes = int(batch.get("completed_bytes") or 0)
    download_speed = int(batch.get("download_speed") or 0)
    percent = int(batch.get("percent") or 0)
    has_active = bool(batch.get("has_active"))
    all_terminal = bool(batch.get("all_terminal"))
    resumable = int(batch.get("resumable_count") or 0)
    cleaned_tasks = int(batch.get("cleaned_tasks") or 0)
    cleanup_pending_count = int(batch.get("cleanup_pending_count") or 0)
    cleanup_error_count = int(batch.get("cleanup_error_count") or 0)
    folder_cleanup_status = str(batch.get("folder_cleanup_status") or "").strip()
    folder_cleanup_message = str(batch.get("folder_cleanup_message") or "").strip()

    if all_terminal:
        phase = "complete"
        message = f"Selesai: {done_tasks}/{total_files} file"
    elif not has_active and (
        cleanup_error_count > 0 or folder_cleanup_status in {"error", "captcha_blocked"}
    ):
        phase = "cleanup_error"
        message = folder_cleanup_message or f"Gagal hapus di PikPak ({cleanup_error_count} file)"
    elif done_tasks == total_files and (cleanup_pending_count > 0 or folder_cleanup_status == "pending"):
        phase = "cleaning"
        message = "Membersihkan file/folder di PikPak…"
    elif has_active:
        phase = "downloading"
        message = f"Mengunduh {done_tasks}/{total_files} file ({percent}%)"
    elif resumable > 0:
        phase = "paused"
        message = f"Dijeda / tertahan: {done_tasks}/{total_files} file"
    else:
        phase = "queued"
        message = f"Menunggu: {done_tasks}/{total_files} file"

    return {
        "phase": phase,
        "message": message,
        "indeterminate": False,
        "overall": {
            "percent": percent,
            "current": done_tasks,
            "total": total_files,
            "unit": "files",
        },
        "transfer": {
            "bytes_current": completed_bytes,
            "bytes_total": total_bytes,
            "speed_bps": download_speed,
        },
        "pikpak": {
            "batch_id": str(batch.get("batch_id") or ""),
            "target_dir": str(batch.get("target_dir") or ""),
            "account_id": str(batch.get("account_id") or ""),
            "account_label": account_label,
            "total_files": total_files,
            "total_folders": total_folders,
            "done_tasks": done_tasks,
            "total_bytes": total_bytes,
            "completed_bytes": completed_bytes,
            "download_speed": download_speed,
            "percent": percent,
            "has_active": has_active,
            "pausable_count": int(batch.get("pausable_count") or 0),
            "resumable_count": resumable,
            "cancellable_count": int(batch.get("cancellable_count") or 0),
            "all_terminal": all_terminal,
            "cleaned_tasks": cleaned_tasks,
            "cleanup_pending_count": cleanup_pending_count,
            "cleanup_error_count": cleanup_error_count,
            "folder_cleanup_status": folder_cleanup_status,
            "folder_cleanup_message": folder_cleanup_message,
            "preparing": False,
        },
    }


def _target_status_for_batch(batch: dict[str, Any]) -> JobStatus:
    if bool(batch.get("all_terminal")):
        return JobStatus.SUCCEEDED
    cleanup_pending = int(batch.get("cleanup_pending_count") or 0)
    cleanup_error = int(batch.get("cleanup_error_count") or 0)
    folder_cleanup_status = str(batch.get("folder_cleanup_status") or "").strip()
    done_tasks = int(batch.get("done_tasks") or 0)
    total_files = int(batch.get("total_files") or 0)
    folder_cleanup_active = (
        folder_cleanup_status == "pending" and (total_files == 0 or done_tasks == total_files)
    )
    if bool(batch.get("has_active")):
        return JobStatus.RUNNING
    if cleanup_error > 0 or folder_cleanup_status in {"error", "captcha_blocked"}:
        return JobStatus.PAUSED
    if cleanup_pending > 0 or folder_cleanup_active:
        return JobStatus.RUNNING
    if int(batch.get("resumable_count") or 0) > 0:
        return JobStatus.PAUSED
    return JobStatus.RUNNING


def validate_pikpak_workspace_directory(directory: str) -> str:
    raw = str(directory or "").strip()
    if not raw or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise DomainError(
            "PIKPAK_DIRECTORY_INVALID",
            "Folder tujuan harus berada di dalam /workspace dan bukan /workspace/tme3bot.",
            status_code=422,
        )
    if raw == "/workspace/":
        return "/workspace"
    if raw == "/workspace":
        return "/workspace"
    if not raw.startswith("/workspace/"):
        raise DomainError(
            "PIKPAK_DIRECTORY_INVALID",
            "Folder tujuan harus berada di dalam /workspace dan bukan /workspace/tme3bot.",
            status_code=422,
        )
    trimmed = raw.rstrip("/")
    rel = trimmed[len("/workspace") :].lstrip("/")
    if not rel:
        return "/workspace"
    segments = rel.split("/")
    for seg in segments:
        if not seg or seg in {".", ".."}:
            raise DomainError(
                "PIKPAK_DIRECTORY_INVALID",
                "Folder tujuan mengandung segmen path yang tidak valid.",
                status_code=422,
            )
    normalized = "/workspace/" + "/".join(segments)
    if normalized == "/workspace/tme3bot" or normalized.startswith("/workspace/tme3bot/"):
        raise DomainError(
            "PIKPAK_DIRECTORY_INVALID",
            "Folder tujuan tidak boleh menggunakan direktori internal /workspace/tme3bot.",
            status_code=422,
        )
    return normalized


def _finalize_enqueued_job(
    *,
    store: Any,
    job_id: str,
    batch_id: str,
    clean_dir: str,
    account_id: str,
    account_label: str,
    manifest: dict[str, Any],
    worker_result: dict[str, Any],
    cleanup_folder_ids: list[str],
) -> None:
    enqueued_items = worker_result.get("items") or []
    created_dirs = worker_result.get("created_dirs") or []
    folders: set[str] = set()
    total_bytes = 0
    completed_bytes = 0
    done_tasks = 0
    has_active = False
    pausable = 0
    resumable = 0
    cancellable = 0
    cleanup_pending = 0
    cleanup_error = 0
    cleaned_tasks = 0
    for item in enqueued_items:
        rel = str(item.get("relative_dir") or "").replace("\\", "/").strip("/")
        if rel:
            acc: list[str] = []
            for part in rel.split("/"):
                if part:
                    acc.append(part)
                    folders.add("/".join(acc))
        st = str(item.get("status") or "")
        tb = int(item.get("total_length") or item.get("expected_size") or 0)
        cb = int(item.get("completed_length") or 0)
        if st in {"complete", "skipped"} and tb > 0:
            cb = tb
        total_bytes += tb
        completed_bytes += min(cb, tb) if tb > 0 else cb
        if st in {"pending", "queued", "active", "refreshing"}:
            has_active = True
            pausable += 1
        if st in {"complete", "skipped", "cancelled"}:
            done_tasks += 1
        else:
            cancellable += 1
        cst = str(item.get("cleanup_status") or "")
        if cst == "pending" and st in {"complete", "skipped"}:
            cleanup_pending += 1
        elif cst in {"error", "captcha_blocked"}:
            cleanup_error += 1
        elif cst == "done":
            cleaned_tasks += 1
        if st in {"paused", "error", "captcha_blocked"} or cst in {"error", "captcha_blocked"}:
            resumable += 1

    total_files = len(enqueued_items)
    folder_cleanup_status = (
        str(worker_result.get("folder_cleanup_status") or "").strip()
        or ("pending" if cleanup_folder_ids else "done")
    )
    if folder_cleanup_status in {"error", "captcha_blocked"} and resumable == 0:
        resumable = 1
    all_terminal = (
        (total_files == 0 or done_tasks == total_files)
        and cleanup_pending == 0
        and cleanup_error == 0
        and folder_cleanup_status not in {"pending", "error", "captcha_blocked"}
    )
    folder_cleanup_active = (
        folder_cleanup_status == "pending" and (total_files == 0 or done_tasks == total_files)
    )
    has_cleanup_error = cleanup_error > 0 or folder_cleanup_status in {"error", "captcha_blocked"}
    has_active = has_active or ((cleanup_pending > 0 or folder_cleanup_active) and not has_cleanup_error)
    percent = (
        100
        if all_terminal
        else (min(100, round((completed_bytes / total_bytes) * 100)) if total_bytes > 0 else 0)
    )
    summary_batch = {
        "batch_id": str(worker_result.get("batch_id") or batch_id),
        "account_id": account_id,
        "target_dir": clean_dir,
        "total_files": total_files,
        "total_folders": len(folders),
        "done_tasks": done_tasks,
        "total_bytes": total_bytes,
        "completed_bytes": completed_bytes,
        "download_speed": 0,
        "percent": percent,
        "has_active": has_active,
        "pausable_count": pausable,
        "resumable_count": resumable,
        "cancellable_count": cancellable,
        "all_terminal": all_terminal,
        "cleaned_tasks": cleaned_tasks,
        "cleanup_pending_count": cleanup_pending,
        "cleanup_error_count": cleanup_error,
        "folder_cleanup_status": folder_cleanup_status,
        "folder_cleanup_message": str(worker_result.get("folder_cleanup_message") or ""),
    }
    if store is not None:
        progress = _batch_to_progress(summary_batch, account_label=account_label)
        target_status = _target_status_for_batch(summary_batch)
        _append_state(
            store,
            job_id,
            target_status,
            "pikpak.enqueued",
            progress=progress,
            result={
                "batch_id": summary_batch["batch_id"],
                "total_files": total_files,
                "total_folders": len(folders),
                "created_dirs": len(created_dirs),
            }
            if target_status == JobStatus.SUCCEEDED
            else None,
        )


def _mark_prepare_failed(
    *,
    store: Any,
    job_id: str,
    initial_progress: dict[str, Any],
    exc: Exception,
) -> None:
    err_msg = str(exc)[:240] or "Gagal menyiapkan unduhan PikPak."
    err_code = getattr(exc, "code", None) or "PIKPAK_PREPARE_FAILED"
    if store is not None:
        failed_progress = dict(initial_progress)
        failed_progress["phase"] = "failed"
        failed_progress["message"] = err_msg
        failed_progress["indeterminate"] = False
        pikpak_meta = dict(failed_progress.get("pikpak") or {})
        pikpak_meta["preparing"] = False
        pikpak_meta["has_active"] = False
        pikpak_meta["all_terminal"] = True
        pikpak_meta["error"] = err_msg
        failed_progress["pikpak"] = pikpak_meta
        try:
            _append_state(
                store,
                job_id,
                JobStatus.FAILED,
                "pikpak.prepare_failed",
                progress=failed_progress,
                error={"code": str(err_code), "message": err_msg},
            )
        except Exception:
            pass


def submit_pikpak_download_job(
    context: Any,
    *,
    actor: Any,
    account_id: str,
    worker_name: str,
    directory: str,
    items: list[dict[str, Any]],
    dispatch_fn: Callable[..., dict[str, Any]],
    service: Any,
    run_inline: bool = False,
) -> dict[str, Any]:
    """Accept PikPak download immediately, run folder scan + worker enqueue in background."""
    clean_account = str(account_id).strip()
    clean_dir = validate_pikpak_workspace_directory(directory)
    service.require_manage_scope(
        clean_account,
        action_label="mengunduh dan menghapus otomatis file PikPak",
    )
    labels = account_label_map(service)
    account_label = labels.get(clean_account) or clean_account
    batch_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    store = _job_store(context)

    selected_names = [str(item.get("name") or "").strip() for item in items if item.get("name")]
    initial_progress = {
        "phase": "preparing",
        "message": "Menyiapkan daftar file PikPak…",
        "indeterminate": True,
        "overall": {"percent": 0, "current": 0, "total": len(items), "unit": "files"},
        "pikpak": {
            "batch_id": batch_id,
            "target_dir": clean_dir,
            "account_id": clean_account,
            "account_label": account_label,
            "total_files": 0,
            "total_folders": 0,
            "done_tasks": 0,
            "total_bytes": 0,
            "completed_bytes": 0,
            "download_speed": 0,
            "percent": 0,
            "has_active": True,
            "pausable_count": 0,
            "resumable_count": 0,
            "cancellable_count": 0,
            "all_terminal": False,
            "cleaned_tasks": 0,
            "cleanup_pending_count": 0,
            "cleanup_error_count": 0,
            "folder_cleanup_status": "",
            "folder_cleanup_message": "",
            "preparing": True,
        },
    }

    if store is not None:
        profile = str(getattr(actor, "profile", "default") or "default")
        actor_uid = int(getattr(actor, "telegram_user_id", 0) or 0)
        job = Job(
            id=job_id,
            kind="pikpak_download",
            profile=profile,
            actor_user_id=actor_uid,
            worker=worker_name,
            status=JobStatus.QUEUED,
            payload={
                "account_id": clean_account,
                "account_label": account_label,
                "batch_id": batch_id,
                "directory": clean_dir,
                "selected_count": len(items),
                "selected_names": selected_names[:5],
            },
            progress=initial_progress,
        )
        store.create(job)

    def _prepare_and_enqueue() -> None:
        try:
            if store is not None:
                current = store.get(job_id)
                if current is not None and current.status == JobStatus.CANCELLED:
                    return
                _append_state(
                    store,
                    job_id,
                    JobStatus.RUNNING,
                    "pikpak.preparing",
                    progress=initial_progress,
                )

            manifest = service.build_download_manifest(clean_account, items)
            if store is not None:
                current = store.get(job_id)
                if current is not None and current.status == JobStatus.CANCELLED:
                    return

            cleanup_folder_ids = list(manifest.get("folder_ids_bottom_up") or [])
            worker_result = dispatch_fn(
                context,
                worker_name,
                "aria2_pikpak_enqueue",
                {
                    "batch_id": batch_id,
                    "account_id": manifest["account_id"],
                    "directory": clean_dir,
                    "items": manifest["items"],
                    "empty_dirs": manifest["empty_dirs"],
                    "cleanup_mode": "empty_folders_bottom_up",
                    "cleanup_folder_ids": cleanup_folder_ids,
                },
                require_enabled=True,
            )
            _finalize_enqueued_job(
                store=store,
                job_id=job_id,
                batch_id=batch_id,
                clean_dir=clean_dir,
                account_id=manifest["account_id"],
                account_label=account_label,
                manifest=manifest,
                worker_result=worker_result,
                cleanup_folder_ids=cleanup_folder_ids,
            )
        except Exception as exc:
            LOGGER.warning("Async PikPak download preparation failed (job=%s): %s", job_id, exc)
            _mark_prepare_failed(
                store=store,
                job_id=job_id,
                initial_progress=initial_progress,
                exc=exc,
            )

    if run_inline:
        _prepare_and_enqueue()
    else:
        worker_thread = threading.Thread(
            target=_prepare_and_enqueue,
            daemon=True,
            name=f"pikpak-prepare-{batch_id[:8]}",
        )
        worker_thread.start()

    return {
        "accepted": True,
        "job_id": job_id,
        "worker": worker_name,
        "directory": clean_dir,
        "account_id": clean_account,
        "account_label": account_label,
        "batch_id": batch_id,
        "items": [],
        "created_dirs": [],
    }


def submit_pikpak_share_import_download_job(
    context: Any,
    *,
    actor: Any,
    account_id: str,
    worker_name: str,
    directory: str,
    share_id: str,
    pass_code_token: str,
    file_ids: list[str],
    selected_names: list[str] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]],
    service: Any,
    run_inline: bool = False,
) -> dict[str, Any]:
    """Import share selection into a dedicated PikPak staging folder then download to Worker."""
    clean_account = str(account_id).strip()
    clean_dir = validate_pikpak_workspace_directory(directory)
    service.require_manage_scope(
        clean_account,
        action_label="mengimpor dari link share dan menghapus otomatis file PikPak",
    )
    clean_share_id, clean_ids, clean_pct = service.validate_share_import_inputs(
        share_id=share_id,
        file_ids=file_ids,
        pass_code_token=pass_code_token,
    )
    clean_names = [str(name).strip()[:255] for name in (selected_names or []) if str(name).strip()]
    labels = account_label_map(service)
    account_label = labels.get(clean_account) or clean_account
    batch_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    store = _job_store(context)

    initial_progress = {
        "phase": "importing_share",
        "message": "Mengimpor dari link share ke folder staging PikPak…",
        "indeterminate": True,
        "overall": {"percent": 0, "current": 0, "total": len(clean_ids), "unit": "files"},
        "pikpak": {
            "batch_id": batch_id,
            "target_dir": clean_dir,
            "account_id": clean_account,
            "account_label": account_label,
            "total_files": 0,
            "total_folders": 0,
            "done_tasks": 0,
            "total_bytes": 0,
            "completed_bytes": 0,
            "download_speed": 0,
            "percent": 0,
            "has_active": True,
            "pausable_count": 0,
            "resumable_count": 0,
            "cancellable_count": 0,
            "all_terminal": False,
            "cleaned_tasks": 0,
            "cleanup_pending_count": 0,
            "cleanup_error_count": 0,
            "folder_cleanup_status": "",
            "folder_cleanup_message": "",
            "preparing": True,
        },
    }

    if store is not None:
        profile = str(getattr(actor, "profile", "default") or "default")
        actor_uid = int(getattr(actor, "telegram_user_id", 0) or 0)
        job = Job(
            id=job_id,
            kind="pikpak_download",
            profile=profile,
            actor_user_id=actor_uid,
            worker=worker_name,
            status=JobStatus.QUEUED,
            payload={
                "source": "share_import",
                "share_id": clean_share_id,
                "account_id": clean_account,
                "account_label": account_label,
                "batch_id": batch_id,
                "directory": clean_dir,
                "selected_count": len(clean_ids),
                "file_ids": list(clean_ids),
                "selected_names": clean_names[:500],
            },
            progress=initial_progress,
        )
        store.create(job)

    def _is_cancelled() -> bool:
        if store is None:
            return False
        current = store.get(job_id)
        return current is not None and current.status == JobStatus.CANCELLED

    def _import_and_enqueue() -> None:
        staging_id = ""
        enqueued = False
        try:
            if _is_cancelled():
                if retry_context and hasattr(service, "store") and hasattr(service.store, "delete_download_context"):
                    service.store.delete_download_context(job_id)
                return
            if store is not None:
                _append_state(
                    store,
                    job_id,
                    JobStatus.RUNNING,
                    "pikpak.importing_share",
                    progress=initial_progress,
                )

            staging = service.ensure_import_staging_folder(clean_account, batch_id)
            staging_id = str(staging.get("id") or "").strip()
            if not staging_id:
                raise DomainError(
                    "PIKPAK_STAGING_FAILED",
                    "Gagal membuat folder staging impor PikPak.",
                    status_code=502,
                )
            if _is_cancelled():
                try:
                    service.trash_entries(clean_account, [staging_id], ignore_missing=True)
                except Exception:
                    pass
                return

            restore = service.import_share(
                clean_account,
                share_id=clean_share_id,
                pass_code_token=clean_pct,
                file_ids=clean_ids,
                parent_id=staging_id,
                wait_timeout=600.0,
            )
            if restore.get("status") != "complete":
                raise DomainError(
                    "PIKPAK_SHARE_IMPORT_TIMEOUT",
                    "Impor share PikPak belum selesai dalam batas waktu.",
                    status_code=504,
                )
            if _is_cancelled():
                try:
                    service.trash_entries(clean_account, [staging_id], ignore_missing=True)
                except Exception:
                    pass
                return

            if store is not None:
                prep_progress = dict(initial_progress)
                prep_progress["phase"] = "preparing"
                prep_progress["message"] = "Menyiapkan daftar file hasil impor…"
                _append_state(
                    store,
                    job_id,
                    JobStatus.RUNNING,
                    "pikpak.preparing",
                    progress=prep_progress,
                )

            listing = service.list_files(clean_account, parent_id=staging_id)
            staged_entries = [
                entry for entry in (listing.get("items") or []) if isinstance(entry, dict) and entry.get("id")
            ]
            if not staged_entries:
                try:
                    service.trash_entries_if_empty(clean_account, [staging_id])
                except Exception:
                    pass
                raise DomainError(
                    "PIKPAK_SHARE_IMPORT_EMPTY",
                    "Tidak ada file selesai di folder staging hasil impor.",
                    status_code=422,
                )

            manifest = service.build_download_manifest(clean_account, staged_entries)
            if _is_cancelled():
                try:
                    service.trash_entries(clean_account, [staging_id], ignore_missing=True)
                except Exception:
                    pass
                return

            cleanup_folder_ids = [staging_id]
            worker_result = dispatch_fn(
                context,
                worker_name,
                "aria2_pikpak_enqueue",
                {
                    "batch_id": batch_id,
                    "account_id": manifest["account_id"],
                    "directory": clean_dir,
                    "items": manifest["items"],
                    "empty_dirs": manifest["empty_dirs"],
                    "cleanup_mode": "staging_folder",
                    "cleanup_folder_ids": cleanup_folder_ids,
                },
                require_enabled=True,
            )
            enqueued = True
            _finalize_enqueued_job(
                store=store,
                job_id=job_id,
                batch_id=batch_id,
                clean_dir=clean_dir,
                account_id=manifest["account_id"],
                account_label=account_label,
                manifest=manifest,
                worker_result=worker_result,
                cleanup_folder_ids=cleanup_folder_ids,
            )
        except Exception as exc:
            LOGGER.warning("Async PikPak share import failed (job=%s): %s", job_id, exc)
            if staging_id and not enqueued:
                try:
                    service.trash_entries_if_empty(clean_account, [staging_id])
                except Exception:
                    pass
            _mark_prepare_failed(
                store=store,
                job_id=job_id,
                initial_progress=initial_progress,
                exc=exc,
            )

    if run_inline:
        _import_and_enqueue()
    else:
        worker_thread = threading.Thread(
            target=_import_and_enqueue,
            daemon=True,
            name=f"pikpak-import-{batch_id[:8]}",
        )
        worker_thread.start()

    return {
        "accepted": True,
        "job_id": job_id,
        "worker": worker_name,
        "directory": clean_dir,
        "account_id": clean_account,
        "account_label": account_label,
        "batch_id": batch_id,
        "share_id": clean_share_id,
        "count": len(clean_ids),
        "file_ids": list(clean_ids),
        "selected_names": clean_names[:500],
        "items": [],
        "created_dirs": [],
    }


def submit_terabox_share_download_job(
    context: Any,
    *,
    actor: Any,
    share_id: str,
    share_url: str = "",
    pass_code: str,
    selections: list[dict[str, Any]],
    worker_name: str,
    directory: str,
    include_share_root: bool = False,
    dispatch_fn: Callable[..., dict[str, Any]],
    service: Any,
    run_inline: bool = False,
    retried_from_job_id: str = "",
) -> dict[str, Any]:
    """Expand a TeraBox share selection and queue its files on the selected Worker."""
    clean_dir = validate_pikpak_workspace_directory(directory)
    if not isinstance(selections, list) or not selections or len(selections) > 500:
        raise DomainError("TERABOX_SELECTION_INVALID", "Pilih setidaknya satu item share TeraBox.", status_code=422)
    clean_share_id = str(share_id or "").strip()
    raw_share_url = str(share_url or "").strip()
    clean_share_url = ""
    if raw_share_url:
        from tme3bot.terabox import parse_terabox_share_url

        parsed_share = parse_terabox_share_url(raw_share_url)
        if parsed_share.share_id != clean_share_id:
            raise DomainError(
                "TERABOX_SHARE_URL_INVALID",
                "Link share TeraBox tidak cocok dengan ID share.",
                status_code=422,
            )
        clean_share_url = parsed_share.canonical_url
    clean_names = [str(item.get("name") or "").strip()[:255] for item in selections if isinstance(item, dict)]
    sanitized_selections = [
        {
            "id": str(item.get("id") or "").strip()[:256],
            "kind": str(item.get("kind") or "").strip()[:32],
            "name": str(item.get("name") or "").strip()[:255],
            "size": max(0, int(item.get("size") or 0)) if str(item.get("size") or "0").isdigit() else 0,
            "path": str(item.get("path") or "").strip()[:4096],
        }
        for item in selections
        if isinstance(item, dict)
    ]
    batch_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    store = _job_store(context)
    clean_pass_code = str(pass_code or "").strip()
    retry_context: dict[str, Any] = {}
    if clean_pass_code:
        retry_context["pass_code"] = clean_pass_code
    if clean_share_url:
        retry_context["share_url"] = clean_share_url
    if retry_context and hasattr(service, "store") and hasattr(service.store, "save_download_context"):
        try:
            service.store.save_download_context(job_id, retry_context)
        except Exception:
            pass
    initial_progress = {
        "phase": "preparing",
        "message": "Menyiapkan file dari share TeraBox…",
        "indeterminate": True,
        "overall": {"percent": 0, "current": 0, "total": len(selections), "unit": "files"},
        "pikpak": {
            "batch_id": batch_id,
            "target_dir": clean_dir,
            "account_id": "terabox",
            "account_label": "TeraBox",
            "total_files": 0,
            "total_folders": 0,
            "done_tasks": 0,
            "total_bytes": 0,
            "completed_bytes": 0,
            "download_speed": 0,
            "percent": 0,
            "has_active": True,
            "pausable_count": 0,
            "resumable_count": 0,
            "cancellable_count": 0,
            "all_terminal": False,
            "cleaned_tasks": 0,
            "cleanup_pending_count": 0,
            "cleanup_error_count": 0,
            "folder_cleanup_status": "",
            "folder_cleanup_message": "",
            "preparing": True,
        },
    }
    if store is not None:
        job_payload: dict[str, Any] = {
            "source": "share_import",
            "provider": "terabox",
            "batch_id": batch_id,
            "account_id": "terabox",
            "account_label": "TeraBox",
            "directory": clean_dir,
            "share_id": clean_share_id,
            "selected_count": len(selections),
            "selected_names": clean_names[:500],
            "selections": sanitized_selections[:500],
            "include_share_root": bool(include_share_root),
        }
        if retried_from_job_id:
            job_payload["retried_from_job_id"] = str(retried_from_job_id).strip()
        store.create(Job(
            id=job_id,
            kind="pikpak_download",
            profile=str(getattr(actor, "profile", "default") or "default"),
            actor_user_id=int(getattr(actor, "telegram_user_id", 0) or 0),
            worker=worker_name,
            status=JobStatus.QUEUED,
            payload=job_payload,
            progress=initial_progress,
        ))

    def _is_cancelled() -> bool:
        if store is None:
            return False
        current = store.get(job_id)
        return current is not None and current.status == JobStatus.CANCELLED

    def _prepare_and_enqueue() -> None:
        context_saved = False
        dispatch_attempted = False
        dispatch_rejected = False
        try:
            if _is_cancelled():
                if retry_context and hasattr(service, "store") and hasattr(service.store, "delete_download_context"):
                    service.store.delete_download_context(job_id)
                return
            if store is not None:
                _append_state(store, job_id, JobStatus.RUNNING, "terabox.preparing", progress=initial_progress)
            prepared = service.prepare_download_manifest(
                clean_share_id,
                share_url=clean_share_url,
                pass_code=clean_pass_code,
                selections=selections,
                include_share_root=bool(include_share_root),
            )
            manifest = {
                "account_id": "terabox",
                "items": prepared["items"],
                "empty_dirs": prepared["empty_dirs"],
            }
            if not manifest["items"] and not manifest["empty_dirs"]:
                raise DomainError("TERABOX_SELECTION_EMPTY", "Pilihan share tidak berisi file.", status_code=422)
            service.store.save_download_context(batch_id, prepared["context"])
            context_saved = True
            if _is_cancelled():
                service.store.delete_download_context(batch_id)
                if retry_context and hasattr(service, "store") and hasattr(service.store, "delete_download_context"):
                    service.store.delete_download_context(job_id)
                return
            dispatch_attempted = True
            try:
                worker_result = dispatch_fn(
                    context,
                    worker_name,
                    "aria2_pikpak_enqueue",
                    {
                        "provider": "terabox",
                        "batch_id": batch_id,
                        "account_id": "terabox",
                        "directory": clean_dir,
                        "items": manifest["items"],
                        "empty_dirs": manifest["empty_dirs"],
                        "cleanup_mode": "none",
                    },
                    require_enabled=True,
                )
            except DomainError as exc:
                # A definitive 4xx means no batch was accepted. For a 5xx or
                # transport failure, the response may have been lost after the
                # worker accepted it, so keep the context available for it.
                dispatch_rejected = (
                    400 <= exc.status_code < 500
                    or bool(getattr(exc, "dispatch_rejected", False))
                )
                raise
            _finalize_enqueued_job(
                store=store,
                job_id=job_id,
                batch_id=batch_id,
                clean_dir=clean_dir,
                account_id="terabox",
                account_label="TeraBox",
                manifest=manifest,
                worker_result=worker_result,
                cleanup_folder_ids=[],
            )
            current_job = store.get(job_id) if store is not None else None
            if current_job is not None and current_job.status.terminal:
                service.store.delete_download_context(batch_id)
            if retry_context and hasattr(service, "store") and hasattr(service.store, "delete_download_context"):
                service.store.delete_download_context(job_id)
        except Exception as exc:
            if context_saved and (not dispatch_attempted or dispatch_rejected):
                service.store.delete_download_context(batch_id)
            LOGGER.warning(
                "Async TeraBox share download failed (job=%s, error=%s)",
                job_id,
                getattr(exc, "code", type(exc).__name__),
            )
            _mark_prepare_failed(
                store=store,
                job_id=job_id,
                initial_progress=initial_progress,
                exc=exc,
            )

    if run_inline:
        _prepare_and_enqueue()
    else:
        threading.Thread(
            target=_prepare_and_enqueue,
            daemon=True,
            name=f"terabox-download-{batch_id[:8]}",
        ).start()
    return {
        "accepted": True,
        "job_id": job_id,
        "worker": worker_name,
        "directory": clean_dir,
        "account_id": "terabox",
        "account_label": "TeraBox",
        "batch_id": batch_id,
        "count": len(selections),
    }


def submit_yandex_share_download_job(
    context: Any,
    *,
    actor: Any,
    share_id: str,
    share_url: str,
    selections: list[dict[str, Any]],
    worker_name: str,
    directory: str,
    include_share_root: bool = False,
    dispatch_fn: Callable[..., dict[str, Any]],
    service: Any,
    run_inline: bool = False,
    retried_from_job_id: str = "",
) -> dict[str, Any]:
    """Queue a no-login Yandex Disk share download directly to a worker without blocking HTTP."""
    clean_dir = validate_pikpak_workspace_directory(directory)
    clean_share_id = str(share_id or "").strip()
    clean_share_url = str(share_url or "").strip()
    if not clean_share_id or not clean_share_url:
        raise DomainError("YANDEX_URL_INVALID", "Share ID dan URL Yandex Disk wajib diisi.", status_code=422)
    if not isinstance(selections, list) or not selections:
        raise DomainError("YANDEX_SELECTION_EMPTY", "Pilih minimal satu file atau folder Yandex Disk.", status_code=422)

    batch_id = uuid.uuid4().hex
    job_id = uuid.uuid4().hex
    store = _job_store(context)
    selected_names = [
        str(sel.get("name") or "").strip()
        for sel in selections
        if isinstance(sel, dict) and str(sel.get("name") or "").strip()
    ]
    initial_progress = {
        "phase": "preparing",
        "message": f"Menyiapkan {len(selections)} item share Yandex Disk...",
        "percent": 0.0,
        "pikpak": {
            "batch_id": batch_id,
            "account_id": "yandex",
            "account_label": "Yandex Disk",
            "directory": clean_dir,
            "preparing": True,
            "total_files": len(selections),
            "done_tasks": 0,
            "active_count": 0,
            "pending_count": len(selections),
            "paused_count": 0,
            "error_count": 0,
            "cancelled_count": 0,
            "completed_bytes": 0,
            "total_bytes": 0,
            "download_speed": 0,
        },
    }
    job_payload: dict[str, Any] = {
        "source": "share_import",
        "provider": "yandex",
        "batch_id": batch_id,
        "account_id": "yandex",
        "account_label": "Yandex Disk",
        "directory": clean_dir,
        "share_id": clean_share_id,
        "share_url": clean_share_url,
        "selections": selections,
        "include_share_root": bool(include_share_root),
        "selected_names": selected_names[:10],
        "selected_count": len(selections),
    }
    if retried_from_job_id:
        job_payload["retried_from_job_id"] = retried_from_job_id
    if store is not None:
        store.create(
            Job(
                id=job_id,
                kind="pikpak_download",
                profile=str(getattr(actor, "profile", "default") or "default"),
                actor_user_id=int(getattr(actor, "telegram_user_id", 0) or 0),
                worker=worker_name,
                status=JobStatus.QUEUED,
                payload=job_payload,
                progress=initial_progress,
            )
        )

    def _is_cancelled() -> bool:
        if store is None:
            return False
        current = store.get(job_id)
        return current is not None and current.status == JobStatus.CANCELLED

    def _prepare_and_enqueue() -> None:
        context_saved = False
        dispatch_attempted = False
        dispatch_rejected = False
        try:
            if _is_cancelled():
                return
            if store is not None:
                _append_state(store, job_id, JobStatus.RUNNING, "yandex.preparing", progress=initial_progress)
            prepared = service.prepare_download_manifest(
                share_id=clean_share_id,
                share_url=clean_share_url,
                selections=selections,
                include_share_root=bool(include_share_root),
            )
            manifest = {
                "account_id": "yandex",
                "items": prepared["items"],
                "empty_dirs": prepared["empty_dirs"],
            }
            if not manifest["items"] and not manifest["empty_dirs"]:
                raise DomainError("YANDEX_SELECTION_EMPTY", "Pilihan share Yandex Disk tidak berisi file.", status_code=422)
            service.store.save_download_context(batch_id, prepared["context"])
            context_saved = True
            if _is_cancelled():
                service.store.delete_download_context(batch_id)
                return
            dispatch_attempted = True
            try:
                worker_result = dispatch_fn(
                    context,
                    worker_name,
                    "aria2_pikpak_enqueue",
                    {
                        "provider": "yandex",
                        "batch_id": batch_id,
                        "account_id": "yandex",
                        "directory": clean_dir,
                        "items": manifest["items"],
                        "empty_dirs": manifest["empty_dirs"],
                        "cleanup_mode": "none",
                    },
                    require_enabled=True,
                )
            except DomainError as exc:
                dispatch_rejected = (
                    400 <= exc.status_code < 500
                    or bool(getattr(exc, "dispatch_rejected", False))
                )
                raise
            _finalize_enqueued_job(
                store=store,
                job_id=job_id,
                batch_id=batch_id,
                clean_dir=clean_dir,
                account_id="yandex",
                account_label="Yandex Disk",
                manifest=manifest,
                worker_result=worker_result,
                cleanup_folder_ids=[],
            )
            current_job = store.get(job_id) if store is not None else None
            if current_job is not None and current_job.status.terminal:
                service.store.delete_download_context(batch_id)
        except Exception as exc:
            if context_saved and (not dispatch_attempted or dispatch_rejected):
                service.store.delete_download_context(batch_id)
            LOGGER.warning(
                "Async Yandex Disk share download failed (job=%s, error=%s)",
                job_id,
                getattr(exc, "code", type(exc).__name__),
            )
            _mark_prepare_failed(
                store=store,
                job_id=job_id,
                initial_progress=initial_progress,
                exc=exc,
            )

    if run_inline:
        _prepare_and_enqueue()
    else:
        threading.Thread(
            target=_prepare_and_enqueue,
            daemon=True,
            name=f"yandex-download-{batch_id[:8]}",
        ).start()
    return {
        "accepted": True,
        "job_id": job_id,
        "worker": worker_name,
        "directory": clean_dir,
        "account_id": "yandex",
        "account_label": "Yandex Disk",
        "batch_id": batch_id,
        "count": len(selections),
    }


def retry_pikpak_download_job(
    context: Any,
    *,
    job_id: str,
    actor: Any,
    dispatch_fn: Callable[..., dict[str, Any]],
    terabox_service: Any,
    yandex_service: Any = None,
    run_inline: bool = False,
) -> dict[str, Any]:
    """Retry a failed TeraBox/Yandex prepare job using its saved selection metadata."""
    store = _job_store(context)
    if store is None:
        raise DomainError("JOB_STORE_UNAVAILABLE", "Penyimpanan job tidak tersedia.", status_code=503)
    job = store.get(str(job_id or "").strip())
    if job is None or job.kind != "pikpak_download":
        raise DomainError("JOB_NOT_FOUND", "Job unduhan tidak ditemukan.", status_code=404)
    if job.status != JobStatus.FAILED:
        raise DomainError("JOB_NOT_RETRYABLE", "Hanya job unduhan yang gagal yang dapat diulang.", status_code=409)
    recent_for_worker = store.list(kind="pikpak_download", worker=job.worker, limit=50)
    if any(str((j.payload or {}).get("retried_from_job_id") or "").strip() == job.id for j in recent_for_worker):
        raise DomainError("JOB_ALREADY_RETRIED", "Job gagal ini sudah diulang sebelumnya.", status_code=409)
    payload = job.payload or {}
    provider = str(payload.get("provider") or "").strip().lower()
    share_id = str(payload.get("share_id") or "").strip()
    share_url = str(payload.get("share_url") or "").strip()
    selections = payload.get("selections")
    directory = str(payload.get("directory") or "").strip()
    worker_name = str(job.worker or "").strip()
    if provider not in {"terabox", "yandex"} or not share_id or not isinstance(selections, list) or not selections or not worker_name:
        raise DomainError(
            "JOB_NOT_RETRYABLE",
            "Job gagal lama ini tidak menyimpan detail sumber share untuk diulang otomatis. Silakan inspect ulang link share.",
            status_code=409,
        )
    if provider == "yandex":
        svc = yandex_service or getattr(context, "yandex_share_service", None)
        if svc is None:
            raise DomainError("YANDEX_UNAVAILABLE", "Layanan Yandex Disk tidak tersedia.", status_code=503)
        return submit_yandex_share_download_job(
            context,
            actor=actor,
            share_id=share_id,
            share_url=share_url,
            selections=selections,
            worker_name=worker_name,
            directory=directory,
            include_share_root=bool(payload.get("include_share_root", False)),
            dispatch_fn=dispatch_fn,
            service=svc,
            run_inline=run_inline,
            retried_from_job_id=job.id,
        )
    pass_code = ""
    saved_share_url = ""
    has_saved_retry_ctx = False
    if terabox_service is not None and hasattr(terabox_service, "store") and hasattr(terabox_service.store, "get_download_context"):
        saved = terabox_service.store.get_download_context(job.id)
        if isinstance(saved, dict):
            has_saved_retry_ctx = True
            pass_code = str(saved.get("pass_code") or "")
            saved_share_url = str(saved.get("share_url") or "")
    result = submit_terabox_share_download_job(
        context,
        actor=actor,
        share_id=share_id,
        share_url=saved_share_url or share_url,
        pass_code=pass_code,
        selections=selections,
        worker_name=worker_name,
        directory=directory,
        include_share_root=bool(payload.get("include_share_root", False)),
        dispatch_fn=dispatch_fn,
        service=terabox_service,
        run_inline=run_inline,
        retried_from_job_id=job.id,
    )
    if has_saved_retry_ctx and hasattr(terabox_service, "store") and hasattr(terabox_service.store, "delete_download_context"):
        terabox_service.store.delete_download_context(job.id)
    return result


def _sample_names_from_payload(payload: dict[str, Any], fallback: Any = None) -> tuple[list[str], int]:
    raw_names = payload.get("selected_names") if isinstance(payload, dict) else None
    clean: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_names, list):
        for item in raw_names:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                clean.append(text)
    if not clean and isinstance(fallback, list):
        for item in fallback:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                clean.append(text)
    selected_count = 0
    if isinstance(payload, dict):
        try:
            selected_count = max(0, int(payload.get("selected_count") or 0))
        except (TypeError, ValueError):
            selected_count = 0
    return clean[:3], max(selected_count, len(clean))


def _is_retryable_failed_job(job: Job) -> bool:
    if job.status != JobStatus.FAILED:
        return False
    payload = job.payload or {}
    return (
        str(payload.get("provider") or "").strip().lower() in {"terabox", "yandex"}
        and bool(str(payload.get("share_id") or "").strip())
        and isinstance(payload.get("selections"), list)
        and len(payload.get("selections") or []) > 0
        and bool(str(job.worker or "").strip())
    )


def _append_unique_strings(target: list[str], seen: set[str], values: Any) -> None:
    if not isinstance(values, (list, tuple)):
        return
    for raw in values:
        item = str(raw or "").strip()
        if item and item not in seen:
            seen.add(item)
            target.append(item)


def share_import_status(context: Any, share_id: str) -> dict[str, Any]:
    """Return distinct imported and active IDs/name fallbacks for one PikPak share."""
    clean_share_id = str(share_id or "").strip()
    store = _job_store(context)
    if not clean_share_id or store is None:
        return {
            "share_id": clean_share_id,
            "imported_file_ids": [],
            "imported_names": [],
            "active_file_ids": [],
            "active_names": [],
        }

    seen_ids: set[str] = set()
    imported_ids: list[str] = []
    seen_names: set[str] = set()
    imported_names: list[str] = []

    seen_active_ids: set[str] = set()
    active_ids: list[str] = []
    seen_active_names: set[str] = set()
    active_names: list[str] = []

    for status, selection in store.pikpak_share_selections(clean_share_id):
        raw_ids = selection.get("file_ids")
        names = selection.get("selected_names")
        if status == "succeeded":
            if raw_ids:
                _append_unique_strings(imported_ids, seen_ids, raw_ids)
            else:
                _append_unique_strings(imported_names, seen_names, names)
        elif raw_ids:
            _append_unique_strings(active_ids, seen_active_ids, raw_ids)
        else:
            _append_unique_strings(active_names, seen_active_names, names)

    return {
        "share_id": clean_share_id,
        "imported_file_ids": imported_ids,
        "imported_names": imported_names,
        "active_file_ids": active_ids,
        "active_names": active_names,
    }


def _provider_share_download_summaries(
    context: Any,
    provider_name: str,
    share_ids: set[str] | list[str] | tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Return latest share download status and succeeded file summaries keyed by share_id."""
    wanted = {str(item or "").strip() for item in share_ids if str(item or "").strip()}
    store = _job_store(context)
    if not wanted or store is None:
        return {}

    status_labels = {
        "processing": "Memproses",
        "failed": "Gagal",
        "cancelled": "Dibatalkan",
        "succeeded": "Sudah diunduh",
    }

    def _map_status(raw_status: Any) -> str:
        text = str(getattr(raw_status, "value", raw_status) or "").strip().lower()
        if text in {"queued", "dispatched", "running", "paused"}:
            return "processing"
        if text == "failed":
            return "failed"
        if text == "cancelled":
            return "cancelled"
        if text == "succeeded":
            return "succeeded"
        return "processing"

    def _sort_key(job: Any) -> tuple[str, str, str]:
        created = getattr(job, "created_at", None)
        updated = getattr(job, "updated_at", None)
        c_str = created.isoformat() if hasattr(created, "isoformat") else str(created or "")
        u_str = updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
        return (c_str, u_str, str(getattr(job, "id", "") or ""))

    names_by_share: dict[str, list[str]] = {}
    seen_by_share: dict[str, set[str]] = {}
    latest_by_share: dict[str, tuple[tuple[str, str, str], str, str]] = {}

    page_size = 200
    offset = 0
    while offset < 1000:
        batch = store.list(
            kind="pikpak_download",
            limit=page_size,
            offset=offset,
        )
        if not batch:
            break
        for job in batch:
            payload = getattr(job, "payload", None) or {}
            if not isinstance(payload, dict):
                continue
            if payload.get("source") != "share_import":
                continue
            if str(payload.get("provider") or "").strip().lower() != provider_name:
                continue
            share_id = str(payload.get("share_id") or "").strip()
            if not share_id or share_id not in wanted:
                continue

            mapped = _map_status(getattr(job, "status", ""))
            key = _sort_key(job)
            job_id = str(getattr(job, "id", "") or "")
            existing_latest = latest_by_share.get(share_id)
            if existing_latest is None or key > existing_latest[0]:
                latest_by_share[share_id] = (key, mapped, job_id)

            if mapped == "succeeded":
                bucket = names_by_share.setdefault(share_id, [])
                seen = seen_by_share.setdefault(share_id, set())
                raw_names = payload.get("selected_names") or []
                if not raw_names and isinstance(payload.get("selections"), list):
                    raw_names = [
                        str(sel.get("name") or "").strip()
                        for sel in payload["selections"]
                        if isinstance(sel, dict)
                    ]
                _append_unique_strings(bucket, seen, raw_names)
        if len(batch) < page_size:
            break
        offset += len(batch)

    all_share_ids = set(latest_by_share.keys()) | set(names_by_share.keys())
    out: dict[str, dict[str, Any]] = {}
    for share_id in all_share_ids:
        file_names = names_by_share.get(share_id, [])
        latest = latest_by_share.get(share_id)
        mapped_status = latest[1] if latest else "succeeded"
        latest_job_id = latest[2] if latest else ""
        out[share_id] = {
            "downloaded": bool(file_names) or mapped_status == "succeeded",
            "status": mapped_status,
            "label": status_labels.get(mapped_status, "Memproses"),
            "job_id": latest_job_id,
            "file_names": file_names,
            "total_files": len(file_names),
        }
    return out


def terabox_share_download_summaries(
    context: Any, share_ids: set[str] | list[str] | tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    return _provider_share_download_summaries(context, "terabox", share_ids)


def yandex_share_download_summaries(
    context: Any, share_ids: set[str] | list[str] | tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    return _provider_share_download_summaries(context, "yandex", share_ids)


def sync_pikpak_worker_batches(
    context: Any,
    worker_name: str,
    live_batches: list[dict[str, Any]],
    *,
    service: Any,
) -> list[dict[str, Any]]:
    """Enrich worker batches with account_label, sync Gateway jobs, and merge preparing/failed jobs."""
    labels = account_label_map(service)
    store = _job_store(context)
    jobs_by_batch: dict[str, Job] = {}
    recent_jobs: list[Job] = []
    if store is not None:
        try:
            recent_jobs = store.list(kind="pikpak_download", worker=worker_name, limit=50)
        except Exception:
            recent_jobs = []
        for job in recent_jobs:
            bid = str((job.payload or {}).get("batch_id") or "").strip()
            if bid:
                jobs_by_batch[bid] = job

    enriched: list[dict[str, Any]] = []
    seen_batch_ids: set[str] = set()
    for raw in live_batches or []:
        batch = dict(raw)
        bid = str(batch.get("batch_id") or "").strip()
        seen_batch_ids.add(bid)
        acc_id = str(batch.get("account_id") or "").strip()
        linked_job = jobs_by_batch.get(bid)
        payload_label = str((linked_job.payload or {}).get("account_label") or "").strip() if linked_job else ""
        is_terabox = bool(linked_job and (linked_job.payload or {}).get("provider") == "terabox")
        is_yandex = bool(linked_job and (linked_job.payload or {}).get("provider") == "yandex") or acc_id == "yandex"
        if is_terabox:
            acc_label = "TeraBox"
        elif is_yandex:
            acc_label = "Yandex Disk"
        else:
            acc_label = labels.get(acc_id) or payload_label or acc_id
        batch["account_label"] = acc_label
        batch["preparing"] = False
        batch["error"] = ""
        batch["retryable"] = False
        worker_sample_names = batch.get("sample_names") if isinstance(batch.get("sample_names"), list) else []
        if worker_sample_names:
            sample_names = [str(n).strip() for n in worker_sample_names if str(n).strip()][:3]
            selected_count = max(int(batch.get("total_files") or 0), len(sample_names))
        else:
            sample_names, selected_count = _sample_names_from_payload(
                (linked_job.payload or {}) if linked_job is not None else {},
            )
            selected_count = max(selected_count, int(batch.get("total_files") or 0))
        batch["sample_names"] = sample_names
        batch["selected_count"] = selected_count
        if linked_job is not None:
            batch["job_id"] = linked_job.id
            if store is not None:
                target_status = _target_status_for_batch(batch)
                next_progress = _batch_to_progress(batch, account_label=acc_label)
                batch_result = (
                    {
                        "batch_id": bid,
                        "total_files": batch.get("total_files", 0),
                        "total_folders": batch.get("total_folders", 0),
                    }
                    if target_status == JobStatus.SUCCEEDED
                    else None
                )
                synced_job: Job | None = None
                if not linked_job.status.terminal:
                    try:
                        synced_job = _append_state(
                            store,
                            linked_job.id,
                            target_status,
                            "pikpak.sync",
                            progress=next_progress,
                            result=batch_result,
                        )
                    except Exception:
                        pass
                elif (
                    linked_job.status == JobStatus.CANCELLED
                    and str((linked_job.error or {}).get("code") or "") == "WORKER_JOB_NOT_ACTIVE"
                    and hasattr(store, "recover_false_absent_pikpak_job")
                ):
                    total_files = int(batch.get("total_files") or 0)
                    done_tasks = int(batch.get("done_tasks") or 0)
                    error_count = int(batch.get("error_count") or 0)
                    cancelled_count = int(batch.get("cancelled_count") or 0)
                    can_recover = (
                        target_status in {JobStatus.RUNNING, JobStatus.PAUSED}
                        or (
                            target_status == JobStatus.SUCCEEDED
                            and error_count == 0
                            and cancelled_count == 0
                            and total_files > 0
                            and done_tasks >= total_files
                        )
                    )
                    if can_recover:
                        try:
                            synced_job = store.recover_false_absent_pikpak_job(
                                linked_job.id,
                                status=target_status,
                                progress=next_progress,
                                result=batch_result,
                            )
                        except Exception as exc:
                            LOGGER.warning(
                                "Failed to recover false-absent pikpak job (job=%s, error=%s)",
                                linked_job.id,
                                type(exc).__name__,
                            )
                if is_terabox and synced_job is not None and synced_job.status.terminal:
                    terabox_service = getattr(context, "terabox_share_service", None)
                    if terabox_service is not None:
                        terabox_service.store.delete_download_context(bid)
                if is_yandex and synced_job is not None and synced_job.status.terminal:
                    yandex_service = getattr(context, "yandex_share_service", None)
                    if yandex_service is not None:
                        yandex_service.store.delete_download_context(bid)
        enriched.append(batch)

    cutoff = utc_now() - timedelta(hours=24)
    retried_job_ids = {
        str((j.payload or {}).get("retried_from_job_id") or "").strip()
        for j in recent_jobs
        if str((j.payload or {}).get("retried_from_job_id") or "").strip()
    }
    for job in recent_jobs:
        bid = str((job.payload or {}).get("batch_id") or "").strip()
        if not bid or bid in seen_batch_ids:
            continue
        is_preparing = job.status in {JobStatus.QUEUED, JobStatus.RUNNING}
        is_recent_failure = (
            job.status == JobStatus.FAILED
            and job.created_at >= cutoff
            and job.id not in retried_job_ids
        )
        if not is_preparing and not is_recent_failure:
            continue
        acc_id = str((job.payload or {}).get("account_id") or "").strip()
        acc_label = labels.get(acc_id) or str((job.payload or {}).get("account_label") or "").strip() or acc_id
        err_msg = ""
        if job.status == JobStatus.FAILED:
            err_msg = str((job.error or {}).get("message") or (job.progress or {}).get("message") or "Gagal menyiapkan unduhan.")
        sample_names, selected_count = _sample_names_from_payload(job.payload or {})
        created_ts = job.created_at.timestamp() if isinstance(job.created_at, datetime) else time.time()
        updated_ts = job.updated_at.timestamp() if isinstance(job.updated_at, datetime) else created_ts
        enriched.append(
            {
                "batch_id": bid,
                "job_id": job.id,
                "account_id": acc_id,
                "account_label": acc_label,
                "target_dir": str((job.payload or {}).get("directory") or ""),
                "phase": str((job.progress or {}).get("phase") or ""),
                "message": str((job.progress or {}).get("message") or ""),
                "sample_names": sample_names,
                "selected_count": selected_count,
                "total_files": 0,
                "total_folders": 0,
                "done_tasks": 0,
                "error_count": 0,
                "total_bytes": 0,
                "completed_bytes": 0,
                "download_speed": 0,
                "percent": 0,
                "has_active": is_preparing,
                "pausable_count": 0,
                "resumable_count": 0,
                "cancellable_count": 1 if is_preparing else 0,
                "all_terminal": not is_preparing,
                "cleaned_tasks": 0,
                "cleanup_pending_count": 0,
                "cleanup_error_count": 0,
                "folder_cleanup_status": "",
                "folder_cleanup_message": "",
                "preparing": is_preparing,
                "error": err_msg,
                "retryable": _is_retryable_failed_job(job),
                "created_at": created_ts,
                "updated_at": updated_ts,
            }
        )

    enriched.sort(key=lambda b: (not bool(b.get("has_active")), -float(b.get("created_at") or 0)))
    return enriched


def sync_active_pikpak_jobs(
    context: Any,
    *,
    dispatch_fn: Callable[..., dict[str, Any]],
    service: Any,
    active_jobs: list[Job] | None = None,
    min_interval_seconds: float = 2.0,
) -> bool:
    """Sync active non-preparing pikpak_download Gateway jobs from their workers."""
    store = _job_store(context)
    if store is None:
        return False
    if active_jobs is None:
        try:
            active_jobs = store.list(
                kind="pikpak_download",
                statuses=(JobStatus.RUNNING.value, JobStatus.PAUSED.value),
                limit=50,
            )
        except Exception:
            return False
    workers_to_sync: set[str] = set()
    for job in active_jobs:
        if job.kind != "pikpak_download" or job.status.terminal:
            continue
        pikpak_meta = (job.progress or {}).get("pikpak") or {}
        if bool(pikpak_meta.get("preparing")):
            continue
        if job.worker:
            workers_to_sync.add(job.worker)
    if not workers_to_sync:
        return False

    now = time.monotonic()
    due_workers: list[str] = []
    with _SYNC_LOCK:
        for worker_name in workers_to_sync:
            last = _LAST_WORKER_SYNC.get(worker_name, 0.0)
            if now - last >= min_interval_seconds:
                _LAST_WORKER_SYNC[worker_name] = now
                due_workers.append(worker_name)

    synced = False
    for worker_name in due_workers:
        try:
            res = dispatch_fn(
                context,
                worker_name,
                "aria2_pikpak_batches",
                require_enabled=False,
            )
            sync_pikpak_worker_batches(
                context,
                worker_name,
                res.get("items") or [],
                service=service,
            )
            synced = True
        except Exception:
            continue
    return synced


def control_pikpak_job(
    context: Any,
    job: Job,
    action: str,
    *,
    dispatch_fn: Callable[..., dict[str, Any]],
) -> Job:
    """Control a pikpak_download job from Activity via the worker's batch control endpoint."""
    store = _job_store(context)
    batch_id = str((job.payload or {}).get("batch_id") or "").strip()
    is_terabox = (job.payload or {}).get("provider") == "terabox"
    is_yandex = (job.payload or {}).get("provider") == "yandex"
    preparing = bool(((job.progress or {}).get("pikpak") or {}).get("preparing"))
    if action == "cancel" and preparing:
        updated = _append_state(
            store,
            job.id,
            JobStatus.CANCELLED,
            "pikpak.cancelled",
            progress={**(job.progress or {}), "phase": "cancelled", "message": "Dibatalkan operator."},
        )
        if is_terabox and batch_id:
            terabox_service = getattr(context, "terabox_share_service", None)
            if terabox_service is not None:
                terabox_service.store.delete_download_context(batch_id)
        if is_yandex and batch_id:
            yandex_service = getattr(context, "yandex_share_service", None)
            if yandex_service is not None:
                yandex_service.store.delete_download_context(batch_id)
        return updated or job
    if not batch_id:
        raise DomainError("PIKPAK_BATCH_MISSING", "Batch ID PikPak tidak ditemukan pada job.", status_code=409)
    dispatch_fn(
        context,
        job.worker,
        "aria2_pikpak_batch_control",
        batch_id,
        action,
        require_enabled=False,
    )
    target_status = {
        "pause": JobStatus.PAUSED,
        "resume": JobStatus.RUNNING,
        "cancel": JobStatus.CANCELLED,
    }[action]
    updated = _append_state(
        store,
        job.id,
        target_status,
        f"pikpak.{action}",
        progress=dict(job.progress or {}),
    )
    if is_terabox and action == "cancel" and batch_id:
        terabox_service = getattr(context, "terabox_share_service", None)
        if terabox_service is not None:
            terabox_service.store.delete_download_context(batch_id)
    if is_yandex and action == "cancel" and batch_id:
        yandex_service = getattr(context, "yandex_share_service", None)
        if yandex_service is not None:
            yandex_service.store.delete_download_context(batch_id)
    return updated or job
